"""Household-local recipe documents, validation, scaling and SQLite storage."""

from __future__ import annotations

from copy import deepcopy
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
from typing import Any, Iterable, Mapping
import unicodedata
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from core import HouseholdError, contains_line_controls
from recipe_quantities import UNITS, normalized_unit, parse_measure, quantity_json, quantity_text, read_quantity
from recipe_libraries import (
    RecipeLibraryError,
    normalize_label_name,
    validate_library_id,
    validate_library_label_ref,
    validate_library_recipe_ref,
)


MAX_RECIPE_BYTES = 256 * 1024
MAX_IMPORT_RECORDS = 10_000
MAX_TEXT = 4_000
DISCOVERY_TTL_DAYS = 30
MAX_UNBOUND_DISCOVERY_SNAPSHOTS = 2_000
MAX_UNBOUND_DISCOVERY_BYTES = 64 * 1024 * 1024
FAILED_DISCOVERY_BINDING_TTL_DAYS = 30
MAX_FAILED_DISCOVERY_BINDINGS = 2_000
MAX_LIBRARY_OPERATIONS = 10_000
MAX_LIBRARY_MAPPINGS = 10_000
FAILED_LIBRARY_OPERATION_TTL_DAYS = 90
LIBRARY_LIFECYCLE_CONFIRMATION_TTL = timedelta(minutes=10)
MANAGED_ASSET_REFERENCE = re.compile(r"sha256:[0-9a-f]{64}(?![0-9a-f])")
ACTIVE_DISCOVERY_BINDING_STATUSES = {"pending", "uncertain"}
LIBRARY_RECIPE_MUTATION_KINDS = {
    "conditional_update", "archive", "delete", "favorite", "label",
}
DISCOVERY_DESTINATION_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,62}")
VALID_RELATIONSHIPS = {"original", "adapted", "inspired_by", "generated", "user_supplied", "unknown"}
VALID_STORAGE = {"full", "link_only"}
RESTRICTED_FULL_HOSTS = {"meny.no", "www.meny.no", "oda.com", "www.oda.com", "mathem.se", "www.mathem.se"}
RECIPE_CATEGORIES = (
    "breakfast", "brunch", "lunch", "dinner", "starter", "side", "dessert", "snack",
    "baking", "bread", "drink", "sauce", "dressing", "condiment", "preserve",
)
CATEGORY_ALIASES = {
    **{category: category for category in RECIPE_CATEGORIES},
    "frokost": "breakfast", "frukost": "breakfast", "brunsj": "brunch", "brunches": "brunch",
    "lunsj": "lunch", "middag": "dinner", "main course": "dinner", "main dish": "dinner",
    "forrett": "starter", "förrätt": "starter", "appetizer": "starter", "appetizers": "starter",
    "starters": "starter", "side dish": "side", "side dishes": "side", "tilbehør": "side",
    "desserts": "dessert", "desserter": "dessert", "etterrett": "dessert", "efterrätt": "dessert",
    "snacks": "snack", "mellommåltid": "snack", "bakst": "baking", "baking recipes": "baking",
    "bread recipes": "bread", "breads": "bread", "brød": "bread", "bröd": "bread",
    "drinks": "drink", "beverage": "drink", "beverages": "drink", "drikke": "drink",
    "sauces": "sauce", "saus": "sauce", "dressings": "dressing",
    "condiments": "condiment", "preserves": "preserve", "syltetøy": "preserve",
}
SERVER_FIELDS = {
    "label_review",
    "id", "revision", "status", "created_at", "updated_at", "created_via",
    "recipe_key", "content_fingerprint", "content_hash", "shopping_requirements",
    "library_id", "library_recipe_ref", "is_favorite", "favorite_revision",
    "entry_origin", "pack", "locally_modified", "recipe_digest", "readiness",
}


class RecipeError(HouseholdError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


class _ReplayConflict(RecipeError):
    """A prior idempotency receipt conflicts with this save request."""


def _normalized_text(value: Any) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip().casefold()


def _bounded_text(value: Any, field: str, *, required: bool = False, maximum: int = MAX_TEXT) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise RecipeError(f"{field} must be text")
    result = unicodedata.normalize("NFC", value).strip()
    if any(0xD800 <= ord(character) <= 0xDFFF for character in result):
        raise RecipeError(f"{field} contains invalid Unicode")
    if required and not result:
        raise RecipeError(f"{field} is required")
    if len(result) > maximum:
        raise RecipeError(f"{field} is too long")
    return result or None


# Scoped to synchronous canonical verification of bytes already in a bank
# revision or explicitly restored private history. Ordinary saves and updates
# reject these labels. Other document and identity checks still run.
_stored_label_review: ContextVar[list[str] | None] = ContextVar("stored_recipe_label_review", default=None)


def _single_line(value: Any, field: str, **options) -> str | None:
    if isinstance(value, str) and contains_line_controls(value):
        fields = _stored_label_review.get()
        if fields is None or field.endswith(".url"):
            raise RecipeError(f"{field} must be single-line text without directional controls")
        fields.append(field)
    return _bounded_text(value, field, **options)


def _favorite_revision(value: Any, field: str) -> int | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise RecipeError(f"{field} must be a non-negative integer or exact text")
    if isinstance(value, int):
        if value < 0:
            raise RecipeError(f"{field} must be a non-negative integer or exact text")
        return value
    if isinstance(value, str):
        checked = _bounded_text(value, field, required=True, maximum=300)
        if checked != value:
            raise RecipeError(f"{field} must be exact text")
        return checked
    raise RecipeError(f"{field} must be a non-negative integer or exact text")


def _finite_positive(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RecipeError(f"{field} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RecipeError(f"{field} must be a positive finite number") from exc
    if not math.isfinite(number) or number <= 0:
        raise RecipeError(f"{field} must be a positive finite number")
    return number


def _check_shape(value: Any, depth: int = 0) -> None:
    if depth > 12:
        raise RecipeError("recipe nesting is too deep")
    if isinstance(value, Mapping):
        if len(value) > 100:
            raise RecipeError("recipe object has too many fields")
        for key, child in value.items():
            if not isinstance(key, str):
                raise RecipeError("recipe keys must be text")
            if any(0xD800 <= ord(character) <= 0xDFFF for character in key):
                raise RecipeError("recipe keys contain invalid Unicode")
            _check_shape(child, depth + 1)
    elif isinstance(value, list):
        if len(value) > 500:
            raise RecipeError("recipe list is too long")
        for child in value:
            _check_shape(child, depth + 1)
    elif isinstance(value, str) and any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise RecipeError("recipe contains invalid Unicode")
    elif isinstance(value, float) and not math.isfinite(value):
        raise RecipeError("recipe numbers must be finite")
    elif not isinstance(value, (str, int, float, bool, type(None))):
        raise RecipeError("recipe contains an unsupported value")


def validate_week(value: Any) -> str:
    match = re.fullmatch(r"(\d{4})-W(\d{2})", str(value or ""))
    if not match:
        raise RecipeError("week must be a valid ISO week in YYYY-Www format")
    try:
        datetime.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
    except ValueError as exc:
        raise RecipeError("week must be a valid ISO week in YYYY-Www format") from exc
    return str(value)


def normalize_source_url(value: Any, *, version: int = 2, field: str = "source.url") -> str | None:
    return _normalize_recipe_url(value, version=version, field=field)


def _normalize_recipe_url(value: Any, *, version: int = 2, attribution: bool = False, field: str = "source.url") -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    text = _single_line(value, field, maximum=2_048)
    if text is None:
        return None
    if any(character == "\\" or character.isspace() or ord(character) < 32 or ord(character) == 127 for character in text):
        raise RecipeError(f"{field} contains forbidden characters")
    try:
        parsed = urlsplit(text or "")
    except ValueError as exc:
        raise RecipeError(f"{field} is invalid") from exc
    scheme = parsed.scheme.casefold()
    if scheme not in ({"http", "https"} if attribution else {"https"}) or not parsed.hostname or parsed.username or parsed.password:
        protocols = "HTTP or HTTPS" if attribution else "HTTPS"
        raise RecipeError(f"{field} must be a credential-free {protocols} URL")
    raw_host = parsed.hostname.casefold().rstrip(".")
    if "%" in raw_host:
        raise RecipeError(f"{field} hostname must not contain percent escapes")
    try:
        host = ipaddress.ip_address(raw_host).compressed
    except ValueError:
        try:
            host = raw_host.encode("idna").decode("ascii").casefold().rstrip(".")
        except UnicodeError as exc:
            raise RecipeError(f"{field} hostname is invalid") from exc
        if not host or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
            for label in host.split(".")
        ):
            raise RecipeError(f"{field} hostname is invalid")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RecipeError(f"{field} is invalid") from exc
    if version == 1 and port not in {None, 443}:
        raise RecipeError(f"{field} must use the standard HTTPS port")
    if port == 0:
        raise RecipeError(f"{field} port is invalid")
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    rendered_host = f"[{host}]" if ":" in host else host
    if port is not None and port != (80 if scheme == "http" else 443):
        rendered_host += f":{port}"
    query = ""
    if version >= 2:
        # Keep original query encoding/order and all unknown identity parameters.
        # Only these explicit advertising/tracking parameters are irrelevant.
        query = "&".join(part for part in parsed.query.split("&") if part and not (
            unquote_plus(part.split("=", 1)[0]).casefold().startswith("utm_")
            or unquote_plus(part.split("=", 1)[0]).casefold() in {"fbclid", "gclid", "msclkid"}
        ))
    return urlunsplit((scheme, rendered_host, path, query, ""))


def normalize_attribution_url(value: Any, *, field: str = "source.original.url") -> str | None:
    # Attribution is a link, never a fetch instruction. Keep an upstream HTTP
    # source honest rather than changing its scheme or losing its credit.
    return _normalize_recipe_url(value, attribution=True, field=field)


def _source(value: Any, *, required: bool = True, version: int = 2) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        if required:
            raise RecipeError("source metadata is required")
        value = {}
    if required and (not isinstance(value.get("kind"), str) or not value["kind"].strip()):
        raise RecipeError("source.kind must be explicit")
    if required and (not isinstance(value.get("relationship"), str) or not value["relationship"].strip()):
        raise RecipeError("source.relationship must be explicit")
    relationship = str(value.get("relationship") or "unknown").casefold()
    if relationship not in VALID_RELATIONSHIPS:
        raise RecipeError("source.relationship is invalid")
    result = {
        "kind": _single_line(value.get("kind") or "unknown", "source.kind", required=True, maximum=40),
        "publisher": _single_line(value.get("publisher"), "source.publisher", maximum=200),
        "title": _single_line(value.get("title"), "source.title", maximum=300),
        "author": _single_line(value.get("author"), "source.author", maximum=200),
        "url": normalize_source_url(value.get("url"), version=version),
        "external_id": _single_line(value.get("external_id"), "source.external_id", maximum=300),
        "relationship": relationship,
    }
    if version >= 2 and value.get("original") is not None:
        original = value["original"]
        fields = {"url", "external_id", "publisher", "author", "title"}
        if not isinstance(original, Mapping) or set(original) - fields:
            raise RecipeError("source.original must contain only attribution fields")
        result["original"] = {
            key: normalize_attribution_url(original.get(key)) if key == "url" else
            _single_line(original.get(key), f"source.original.{key}", maximum=300)
            for key in sorted(fields)
        }
    return result


_SOURCE_INGREDIENT_IDENTITIES = {
    "en": {
        "cornflour": "maisstivelse",
        "corn flour": "maismel",
        "coriander leaves": "korianderblader",
        "coriander leaf": "korianderblader",
        "fresh coriander leaves": "ferske korianderblader",
        "coriander seeds": "korianderfrø",
        "coriander seed": "korianderfrø",
        "chili powder": "chilipulver",
        "chilli powder": "chilipulver",
        "caster sugar": "finkornet sukker",
        "icing sugar": "melis",
        "self-raising flour": "selvhevende hvetemel",
        "self raising flour": "selvhevende hvetemel",
        "self-rising flour": "selvhevende hvetemel",
        "double cream": "kremfløte, minst 48 % fett",
        "swede": "kålrot",
        "rutabaga": "kålrot",
        "mincemeat": "britisk fruktfyll til bakst",
        "garlic": "hvitløk",
        "garlic cloves": "hvitløk",
        "spring onion": "vårløk",
        "spring onions": "vårløk",
        "broccoli": "brokkoli",
        "cod fillet": "torskefilet",
        "salmon fillet": "laksefilet",
        "salted butter": "saltet smør",
        "unsalted butter": "usaltet smør",
        "whole milk": "helmelk",
        "skimmed milk": "skummet melk",
        "beef mince": "kjøttdeig av storfe",
        "pork mince": "kjøttdeig av svin",
        "chicken mince": "kjøttdeig av kylling",
        "beef and pork mince": "kjøttfarse av storfe og svin",
        "olive oil": "olivenolje",
        "vegetable oil": "matolje",
        "sunflower oil": "solsikkeolje",
        "kefir grains": "kefirkorn",
        "chicken breast": "kyllingbryst",
        "chicken breasts": "kyllingbryst",
        "chicken thigh": "kyllinglår",
        "chicken thighs": "kyllinglår",
        "small potatoes": "små poteter",
        "lamb sausage": "lammepølse",
        "lamb sausages": "lammepølser",
        "cherry tomato": "cherrytomat",
        "cherry tomatoes": "cherrytomater",
        "salmon fillets": "laksefilet",
        "acorn": "eikenøtt",
        "acorns": "eikenøtter",
        "egg white": "eggehvite",
        "egg whites": "eggehviter",
        "cloves": "nellikspiker",
        "canned palm-nut extract": "hermetisk palmenøttekstrakt",
        "plain flour": "hvetemel",
        "flour": "hvetemel",
        "sugar": "sukker",
        "butter": "smør",
        "cream": "fløte",
        "milk": "melk",
        "egg": "egg",
        "eggs": "egg",
        "large egg": "store egg",
        "large eggs": "store egg",
        "rice": "ris",
        "water": "vann",
        "salt": "salt",
        "black pepper": "svart pepper",
        "tomato": "tomat",
        "tomatoes": "tomat",
        "onion": "gul løk",
        "onions": "gul løk",
        "potato": "potet",
        "potatoes": "potet",
        "carrot": "gulrot",
        "carrots": "gulrot",
        "chicken": "kylling",
        "beef": "storfe",
        "pork": "svin",
        "salmon": "laks",
        "cod": "torsk",
    },
    "da": {
        "hvidløg": "hvitløk",
        "forårsløg": "vårløk",
        "broccoli": "brokkoli",
        "piskefløde 38 %": "kremfløte, 38 % fett",
        "hakket okse- og svinekød": "kjøttfarse av storfe og svin",
        "okse- og svinefars": "kjøttfarse av storfe og svin",
    },
    "sv": {
        "vitlök": "hvitløk", "salladslök": "vårløk", "broccoli": "brokkoli",
        "majsstärkelse": "maisstivelse", "majsmjöl": "maismel",
        "korianderblad": "korianderblader", "färska korianderblad": "ferske korianderblader",
        "korianderfrön": "korianderfrø", "chilipulver": "chilipulver",
        "finkornigt strösocker": "finkornet sukker", "florsocker": "melis",
        "självjäsande vetemjöl": "selvhevende hvetemel",
        "vispgrädde, minst 48 % fett": "kremfløte, minst 48 % fett",
        "vispgrädde, 38 % fett": "kremfløte, 38 % fett",
        "kålrot": "kålrot", "saltat smör": "saltet smør", "osaltat smör": "usaltet smør",
        "standardmjölk": "helmelk", "skummjölk": "skummet melk",
        "nötfärs": "kjøttdeig av storfe", "fläskfärs": "kjøttdeig av svin",
        "kycklingfärs": "kjøttdeig av kylling",
        "köttfärs av nöt och fläsk": "kjøttfarse av storfe og svin",
        "olivolja": "olivenolje", "olja": "matolje", "kycklingbröst": "kyllingbryst",
        "vetemjöl": "hvetemel", "ris": "ris", "vatten": "vann", "salt": "salt",
    },
}
_AMBIGUOUS_SOURCE_IDENTITIES = {"da": {"fars"}}


def _source_ingredient_identity(
    value: str, language: str | None, *, require_reviewed: bool = False,
) -> tuple[str, bool]:
    """Apply only reviewed whole-identity source mappings; never word-by-word translation."""
    normalized = " ".join(unicodedata.normalize("NFC", value).split()).casefold()
    family = str(language or "").split("-", 1)[0].casefold()
    mapped = _SOURCE_INGREDIENT_IDENTITIES.get(family, {}).get(normalized)
    if mapped is not None:
        return mapped, False
    trusted_identities = {
        mapped_identity.casefold()
        for identities in _SOURCE_INGREDIENT_IDENTITIES.values()
        for mapped_identity in identities.values()
    } | {
        "gochujang", "paneer", "tahini", "panko", "masa harina", "tofu", "pasta",
        "mel", "olje", "parmesan",
    }
    unresolved = normalized in _AMBIGUOUS_SOURCE_IDENTITIES.get(family, set())
    if require_reviewed and family and family not in {"nb", "no", "nn"} and normalized not in trusted_identities:
        unresolved = True
    return value, unresolved


def source_ingredient_identity(
    value: str, language: str | None, *, require_reviewed: bool = True,
) -> tuple[str, bool]:
    """Return the reviewed shopping identity and whether human review remains."""
    return _source_ingredient_identity(value, language, require_reviewed=require_reviewed)


# A publisher's standalone trailing annotation describes the ingredient row.
# Keep it in the source evidence while shopping for the food name itself.
_SOURCE_OPTIONAL = re.compile(r"(.+?\S|\S)\s*\(\s*(?:kan sløyfes|valgfri(?:tt)?|optional)\s*\)\s*", re.IGNORECASE)
_ATTACHED_METRIC_UNIT = re.compile(r"^(\s*\d+(?:[.,]\d+)?)(kg|mg|g|ml|cl|dl|l)(?=\s)", re.IGNORECASE)
# What follows a first amount is another amount of the same line: a joiner or
# range mark and a number ("+ 2 ss", "og 1 ts", "til 300 g", "- 300g"), or a
# number with its own unit ("1kg 200g mel"). "2% melk" is neither.
_SECOND_AMOUNT = re.compile(
    r"(?:(?:\+|&|[/|–—-]|(?:pluss?|samt|och|og|and|til|to|or|eller)\b)\s*(?:\d|[¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])"
    r"|\d+(?:[.,]\d+)?\s*(?:kg|mg|g|ml|cl|dl|l|ss|ts|stk)\b)", re.IGNORECASE)

# A separately stated amount after a named food must not become part of its
# shopping identity. Keep proportional wording ("2% milk") unaffected.
_JOINED_SOURCE_AMOUNT = re.compile(
    r"(?:(?<!\w)(?:og|och|and|pluss?|samt|or|eller)\b|[+&;]|(?<!\d)[/|])\s*(?=[0-9¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])",
    re.IGNORECASE,
)


# Both modifiers share the noun "oil". The BBC formulation sometimes adds an
# unmeasured frying allowance, which must never be counted as exactly one tbsp.
SOURCE_OIL_CHOICE = re.compile(
    r"(?<![\w.,/])([1-9]\d{0,2})\s+(tbsp)\s+sunflower\s+or\s+vegetable\s+oil\b"
    r"(?:,?\s+(plus\s+a\s+little\s+extra\s+for\s+frying)\b)?", re.IGNORECASE,
)


def source_ingredient(
    text: str, *, item: str | None = None, measure: str | None = None,
    language: str | None = None, preserve_source_item: bool = False,
    attached_metric_units: bool = False, numeric_measure: bool = False,
) -> dict[str, Any]:
    """Parse source quantity and use reviewed language-aware semantic identities.

    attached_metric_units also reads a metric unit written against its number
    ("600g carrots"), as recipe sites commonly print it. Imported pages and
    pasted text opt in; the reviewed collection build keeps its own recovery
    step. numeric_measure marks a measure built from a number in the source data.
    """
    source_item = item or text
    optional_marker = None if preserve_source_item else _SOURCE_OPTIONAL.fullmatch(source_item)
    compound = _JOINED_SOURCE_AMOUNT.search(source_item) is not None
    if optional_marker and not compound:
        source_item = optional_marker[1]
    quantity = unit = None
    preparation_note = None
    if measure is not None:
        quantity, unit = parse_measure(measure, numeric=numeric_measure)
    # Text spanning several lines is more than one ingredient and stays unread.
    elif item is None and not re.search(r"[\r\n]", text.strip()):
        # Single spaces also keep the unit patterns below linear on a hostile line.
        parse_text = " ".join(source_item.split())
        if not preserve_source_item:
            # A båt of garlic is a clove; a båt of another food is not.
            garlic = re.fullmatch(r"(.+) båt(?:er)? hvitløk", parse_text, re.IGNORECASE)
            if garlic and parse_measure(f"{garlic[1]} fedd")[0] is not None:
                parse_text = f"{garlic[1]} fedd hvitløk"
            fruit = re.fullmatch(r"saft(?:en)? av (.+?) (?:(?:stk\.?|stykk) )?(lime|sitron|appelsin)",
                                 parse_text, re.IGNORECASE)
            if fruit and parse_measure(f"{fruit[1]} stk")[0] is not None:
                parse_text = f"{fruit[1]} stk {fruit[2]}"
                preparation_note = "Bruk saften av frukten."
        if attached_metric_units:
            # Count an explicitly sized whole egg, retaining the size in the item.
            sized_eggs = re.fullmatch(r"([1-9]\d{0,2}) (large eggs?)", parse_text, re.IGNORECASE)
            if sized_eggs:
                parse_text = f"{sized_eggs[1]} stk {sized_eggs[2]}"
            if SOURCE_OIL_CHOICE.fullmatch(parse_text):
                # The caller may choose a complete oil identity during interpretation.
                parse_text = ""
            parse_text = _ATTACHED_METRIC_UNIT.sub(r"\1 \2", parse_text)
            # Swedish retailer pages state these short metric measures. Apply
            # them to each measured clause before validating the whole amount.
            if str(language or "").split("-")[0].casefold() == "sv":
                swedish = re.fullmatch(r"(.+?) (st|tsk|msk|krm) (.+)", parse_text, re.IGNORECASE)
                if swedish:
                    unit_alias = {"st": "stk", "tsk": "ts", "msk": "ss", "krm": "ml"}[swedish[2].casefold()]
                    parse_text = f"{swedish[1]} {unit_alias} {swedish[3]}"
        for candidate in sorted(UNITS, key=len, reverse=True):
            suffix = r"\.?" if candidate in {"stk", "ss", "ts", "pk"} else ""
            matched = re.fullmatch(r"(.+?)\s+" + re.escape(candidate) + suffix + r"\s+(.+)", parse_text, re.IGNORECASE)
            if matched:
                # Commit only a complete reading. A unit word later in a
                # descriptive line ("..., ca. 150 g per stk") is not this
                # line's unit, and "1 dl + 2 ss sugar" is not one dl of
                # "+ 2 ss sugar"; both stay unresolved for the caller.
                amount, measured_unit = parse_measure(f"{matched[1]} {candidate}")
                if (amount is not None and not _SECOND_AMOUNT.match(matched[2])
                        and not _JOINED_SOURCE_AMOUNT.search(matched[2])):
                    quantity, unit, source_item = amount, measured_unit, matched[2]
                    break
    normalized_item, identity_review_required = _source_ingredient_identity(
        source_item, language,
    )
    evidence = {"basis": "source", "input": text}
    unit_evidence = deepcopy(evidence)
    if unit in {"tsp", "teaspoon", "teaspoons", "tbsp", "tablespoon", "tablespoons"}:
        unit_evidence = {"basis": "estimate", "input": text, "assumptions": "Use the metric culinary measure: teaspoon=5 ml and tablespoon=15 ml; source locale is unverified."}
    # A marker on one component cannot allow the whole unresolved line to be omitted.
    optional_flags = {"optional": False} if compound else {"optional": True} if optional_marker else {}
    return {**optional_flags, **({"notes": preparation_note} if preparation_note else {}),
            "item": source_item if preserve_source_item else normalized_item,
            "raw": text, "original_text": text,
            "amount": measure,
            "quantity": quantity, "unit": unit,
            "scalable": not identity_review_required and quantity is not None and unit in UNITS,
            "evidence": {"quantity": deepcopy(evidence), "unit": unit_evidence}}


def source_ingredient_parts(text: str, *, language: str, max_rows: int) -> list[dict[str, Any]]:
    """Split only explicit additive quantities of independently identifiable foods."""
    joins = list(_JOINED_SOURCE_AMOUNT.finditer(text))
    if (joins and len(joins) < max_rows
            and all(join[0].strip() not in {"/", "|"} for join in joins)
            and not re.search(r"\b(?:or|eller)\b|[/|]\s*[A-Za-zÆØÅæøå]", text, re.IGNORECASE)):
        parts = _JOINED_SOURCE_AMOUNT.split(text)
        parsed = [source_ingredient(part.strip(), language=language, attached_metric_units=True) for part in parts]
        known_foods = {item for mapping in _SOURCE_INGREDIENT_IDENTITIES.values() for item in mapping.values()}
        known_foods.update({"løk", "melk", "fløte", "smør", "mel", "sukker", "olje", "sitron", "lime", "appelsin"})
        if all(row["scalable"] and row["item"].casefold() in known_foods for row in parsed):
            return parsed
    return [source_ingredient(text, language=language, attached_metric_units=True)]


def source_ingredient_rows(lines: list[str], *, language: str) -> list[dict[str, Any]]:
    rows = []
    for index, text in enumerate(lines, 1):
        # Reserve one row for every later source line, even when a split cannot fit.
        capacity = 200 - len(rows) - (len(lines) - index)
        rows.extend(source_ingredient_parts(text, language=language, max_rows=capacity))
    return rows


def source_ingredient_sections(
    lines: list[str], *, language: str | None = None, attached_metric_units: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep RecipeSage's bracketed component headings out of shopping goods.

    Each following ingredient keeps its exact section heading in notes. Empty
    or trailing sections have no ingredient to annotate and go to recipe notes.
    Ingredient source lines and their amount evidence remain unchanged.
    """
    ingredients, empty_sections = [], []
    section = None
    section_unused = False
    for text in lines:
        if re.fullmatch(r"\[[^\[\]\r\n]+\]", text):
            if section_unused:
                empty_sections.append(section)
            section, section_unused = text, True
            continue
        ingredient = source_ingredient(text, language=language, attached_metric_units=attached_metric_units)
        if section is not None:
            ingredient["notes"] = section
        ingredients.append(ingredient)
        section_unused = False
    if section_unused:
        empty_sections.append(section)
    return ingredients, empty_sections


def source_yield(text: str) -> tuple[dict[str, Any], float | None]:
    quantity = unit = portions = None
    serves = re.fullmatch(r"\s*(?:serves|(?:antall\s+)?porsjoner|(?:antal\s+)?portioner)"
                          r"(?:\s*:\s*|\s+)(\d+(?:[.,]\d+)?)\s*", text, re.IGNORECASE)
    matched = serves or re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s+(.+?)\s*", text)
    if matched:
        try:
            quantity = quantity_json(read_quantity(matched[1].replace(",", ".")))
            unit = "servings" if serves else matched[2]
            if unit.casefold() in {"serving", "servings", "portion", "portions", "porsjon", "porsjoner", "portioner",
                                   "people", "persons", "person", "personer", "pers", "pers."}:
                portions = float(read_quantity(quantity))
        except ValueError:
            pass
    evidence = {"basis": "source", "input": text}
    return {"original_text": text, "quantity": quantity, "unit": unit,
            "evidence": {"quantity": deepcopy(evidence), "unit": deepcopy(evidence)}}, portions


def _rights(value: Any, *, version: int = 2) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise RecipeError("rights metadata is required")
    storage = str(value.get("storage") or value.get("content_mode") or "").casefold()
    if storage == "transient":
        raise RecipeError("transient recipes cannot be persisted")
    if storage not in VALID_STORAGE:
        raise RecipeError("rights.storage must be full or link_only")
    result = {
        "storage": storage,
        "license": _bounded_text(value.get("license"), "rights.license", maximum=200),
        "license_url": normalize_source_url(value.get("license_url"), version=version, field="rights.license_url"),
        "credit": _bounded_text(value.get("credit"), "rights.credit", maximum=500),
    }
    if version >= 2 and value.get("storage_decision") is not None:
        from web_recipes import storage_decision
        try:
            decision = storage_decision(value["storage_decision"], source_kind="transcript")
        except ValueError as exc:
            raise RecipeError(str(exc)) from exc
        if decision["storage"] != storage:
            raise RecipeError("storage decision differs from retained content")
        result["storage_decision"] = decision
    return result


def _external_snapshot(value: Any, source: Mapping[str, Any], *, version: int = 2) -> dict[str, Any] | None:
    required = (str(source.get("kind") or "").casefold() in {"themealdb", "wikibooks"}
                and source.get("relationship") != "adapted")
    if value is None and not required:
        return None
    if not isinstance(value, Mapping):
        raise RecipeError("external_snapshot metadata is required")
    fetched_at = _bounded_text(value.get("fetched_at"), "external_snapshot.fetched_at", required=True, maximum=100)
    try:
        parsed_at = datetime.fromisoformat(fetched_at)
    except ValueError as exc:
        raise RecipeError("external_snapshot.fetched_at must be an ISO timestamp") from exc
    if parsed_at.tzinfo is None:
        raise RecipeError("external_snapshot.fetched_at must include a timezone")
    content_hash = _bounded_text(value.get("content_hash"), "external_snapshot.content_hash", required=True, maximum=64)
    if re.fullmatch(r"[a-f0-9]{64}", content_hash or "") is None:
        raise RecipeError("external_snapshot.content_hash must be a SHA-256 digest")
    return {
        "fetched_at": fetched_at,
        "content_hash": content_hash,
        "source_revision_id": _bounded_text(
            value.get("source_revision_id"), "external_snapshot.source_revision_id", maximum=200,
        ),
        "permanent_url": normalize_source_url(value.get("permanent_url"), version=version, field="external_snapshot.permanent_url"),
        "changes": _bounded_text(value.get("changes"), "external_snapshot.changes", required=required, maximum=1_000),
    }


def _format_number(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return format(value, ".15g")


def _store_product_hint(value: Any, field: str) -> dict[str, Any] | None:
    """Validate advisory retailer evidence without treating it as a product fact."""
    if value is None:
        return None
    required = {"provider", "product_ref", "name", "url", "relationship"}
    if not isinstance(value, Mapping) or set(value) != required:
        raise RecipeError(f"{field} has unsupported fields")
    provider = value.get("provider")
    product_ref = value.get("product_ref")
    name = _single_line(value.get("name"), f"{field}.name", required=True, maximum=300)
    url = value.get("url")
    relationship = value.get("relationship")
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (
        provider != "oda"
        or type(product_ref) is not int or product_ref <= 0
        or relationship != "source_recipe_association"
        or parsed is None or parsed.scheme != "https"
        or parsed.hostname not in {"oda.com", "www.oda.com"}
        or parsed.netloc != parsed.hostname or parsed.query or parsed.fragment
        or re.fullmatch(rf"/no/products/{product_ref}-[A-Za-z0-9._~-]+/", parsed.path) is None
    ):
        raise RecipeError(f"{field} is not a valid Oda recipe-product association")
    return {
        "provider": provider,
        "product_ref": product_ref,
        "name": name,
        "url": url,
        "relationship": relationship,
    }


def _ingredient_v1(
    value: Any, index: int, *, trusted_store_product_hints: bool = False,
) -> dict[str, Any]:
    if isinstance(value, str):
        text = _bounded_text(value, f"ingredients[{index}]", required=True, maximum=500)
        return {"raw": text, "item": text, "quantity": None, "unit": None, "scalable": False, "notes": None, "optional": bool(re.search(r"\(\s*(?:optional|valgfri(?:tt)?)\b", text, re.I)), "pantry": False}
    if not isinstance(value, Mapping):
        raise RecipeError(f"ingredients[{index}] must be text or an object")
    raw = _bounded_text(value.get("raw"), f"ingredients[{index}].raw", maximum=500)
    supplied_amount = _bounded_text(value.get("amount"), f"ingredients[{index}].amount", maximum=100)
    item = _single_line(value.get("item") or value.get("name"), f"ingredients[{index}].item", required=True, maximum=300)
    quantity = value.get("quantity")
    unit = _single_line(value.get("unit"), f"ingredients[{index}].unit", maximum=40)
    scalable = value.get("scalable", quantity is not None)
    if not isinstance(scalable, bool):
        raise RecipeError(f"ingredients[{index}].scalable must be true or false")
    if scalable:
        quantity = _finite_positive(quantity, f"ingredients[{index}].quantity")
        if not unit:
            raise RecipeError(f"ingredients[{index}].unit is required when scalable")
    elif quantity is not None:
        quantity = _finite_positive(quantity, f"ingredients[{index}].quantity")
    optional = value.get("optional", False)
    if "optional" not in value and re.search(r"\(\s*(?:optional|valgfri(?:tt)?)\b", " ".join(v for v in (raw, item) if v), re.I):
        optional = True
    pantry = value.get("pantry", False)
    if not isinstance(optional, bool) or not isinstance(pantry, bool):
        raise RecipeError(f"ingredients[{index}].optional and pantry must be true or false")
    if scalable:
        display = " ".join((_format_number(quantity), unit, item))
    else:
        display = raw or " ".join(part for part in (supplied_amount, item) if part) or item
    result = {
        "raw": display,
        "item": item,
        "quantity": quantity,
        "unit": unit,
        "scalable": scalable,
        "notes": _bounded_text(value.get("notes"), f"ingredients[{index}].notes", maximum=500),
        "optional": optional,
        "pantry": pantry,
    }
    if isinstance(quantity, float) and unit:
        result["amount"] = f"{_format_number(quantity)} {unit}"
    elif supplied_amount:
        result["amount"] = supplied_amount
    if "_store_product_hint" in value and not trusted_store_product_hints:
        raise RecipeError("_store_product_hint is service-owned retailer evidence")
    hint = _store_product_hint(value.get("_store_product_hint"), f"ingredients[{index}]._store_product_hint")
    if hint is not None:
        result["_store_product_hint"] = hint
    return result


def _quantity(value: Any, field: str) -> dict[str, int] | None:
    if value is None:
        return None
    try:
        return quantity_json(read_quantity(value))
    except ValueError as exc:
        raise RecipeError(f"{field}: {exc}") from exc


def _evidence(value: Any, field: str, *, original: str | None = None, basis: str = "unknown") -> dict[str, Any]:
    if value is None:
        value = {"basis": basis, "input": original}
    if not isinstance(value, Mapping) or set(value) - {"basis", "input", "assumptions", "conversion", "calculation", "acceptance", "project_review"}:
        raise RecipeError(f"{field} contains unsupported evidence fields")
    basis = value.get("basis", "unknown")
    if not isinstance(basis, str) or basis not in {"source", "user", "estimate", "unknown"}:
        raise RecipeError(f"{field}.basis must be source, user, estimate or unknown")
    result = {"basis": basis, **{
        key: _bounded_text(value.get(key), f"{field}.{key}", maximum=1000)
        for key in ("input", "assumptions", "conversion")
    }}
    calculation = value.get("calculation")
    if calculation is not None:
        required = {"operation", "input_quantity", "factor"}
        dependency = {"input_portions", "portions_evidence"}
        if not isinstance(calculation, Mapping) or set(calculation) not in (required, required | dependency) or calculation["operation"] != "portion_scale":
            raise RecipeError(f"{field}.calculation is unsupported")
        result["calculation"] = {
            "operation": "portion_scale",
            "input_quantity": _quantity(calculation["input_quantity"], f"{field}.calculation.input_quantity"),
            "factor": _quantity(calculation["factor"], f"{field}.calculation.factor"),
        }
        if any(result["calculation"][key] is None for key in ("input_quantity", "factor")):
            raise RecipeError(f"{field}.calculation needs exact quantities")
        if "input_portions" in calculation:
            result["calculation"]["input_portions"] = _quantity(calculation["input_portions"], f"{field}.calculation.input_portions")
            portion_evidence = calculation["portions_evidence"]
            if result["calculation"]["input_portions"] is None or not isinstance(portion_evidence, Mapping) or "calculation" in portion_evidence:
                raise RecipeError(f"{field}.calculation needs original serving evidence")
            result["calculation"]["portions_evidence"] = _evidence(portion_evidence, f"{field}.calculation.portions_evidence")
    review = value.get("project_review")
    if review is not None:
        if basis != "estimate" or not result["assumptions"] or not isinstance(review, Mapping) or set(review) != {"publisher", "pack_id", "pack_version"}:
            raise RecipeError(f"{field}.project_review requires an estimate with explicit assumptions")
        result["project_review"] = {key: _bounded_text(review.get(key), f"{field}.project_review.{key}", required=True, maximum=128)
                                    for key in ("publisher", "pack_id", "pack_version")}
    acceptance = value.get("acceptance")
    if acceptance is not None:
        if basis != "estimate" or not isinstance(acceptance, Mapping) or set(acceptance) != {"recipe_digest", "statement"}:
            raise RecipeError(f"{field}.acceptance is invalid")
        digest = acceptance.get("recipe_digest")
        if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise RecipeError(f"{field}.acceptance needs an exact recipe digest")
        result["acceptance"] = {"recipe_digest": digest, "statement": _bounded_text(acceptance.get("statement"), f"{field}.acceptance.statement", required=True, maximum=500)}
    return result


def _amount_evidence(value: Any, field: str, *, original: str | None, basis: str) -> dict[str, Any]:
    value = {} if value is None else value
    if not isinstance(value, Mapping) or set(value) - {"quantity", "unit"}:
        raise RecipeError(f"{field} must contain quantity and unit evidence only")
    return {key: _evidence(value.get(key), f"{field}.{key}", original=original, basis=basis) for key in ("quantity", "unit")}


def _ingredient(
    value: Any, index: int, *, basis: str,
    trusted_store_product_hints: bool = False,
) -> dict[str, Any]:
    field = f"ingredients[{index}]"
    if isinstance(value, str):
        value = {"raw": value, "item": value, "original_text": value, "scalable": False}
    if not isinstance(value, Mapping):
        raise RecipeError(f"{field} must be text or an object")
    item = _single_line(value.get("item") or value.get("name"), f"{field}.item", required=True, maximum=300)
    raw = _bounded_text(value.get("raw"), f"{field}.raw", maximum=500)
    original = _bounded_text(value.get("original_text", raw), f"{field}.original_text", maximum=500)
    quantity = _quantity(value.get("quantity"), f"{field}.quantity")
    unit = _single_line(value.get("unit"), f"{field}.unit", maximum=40)
    unit = normalized_unit(unit) or None
    if unit is not None and len(unicodedata.normalize("NFC", unit)) > 40:
        # Case folding can lengthen text; the stored form must pass the same
        # NFC-measured limit when it is read back.
        raise RecipeError(f"{field}.unit is too long")
    scalable = value.get("scalable", quantity is not None)
    if not isinstance(scalable, bool) or (scalable and (quantity is None or unit is None)):
        raise RecipeError(f"{field} scalable quantity requires a positive amount and unit")
    flags = {key: value.get(key, False) for key in ("optional", "pantry")}
    if "optional" not in value and re.search(r"\(\s*(?:optional|valgfri(?:tt)?)\b", " ".join(v for v in (original, raw, item) if v), re.I):
        flags["optional"] = True
    if any(not isinstance(flag, bool) for flag in flags.values()):
        raise RecipeError(f"{field} optional and pantry must be true or false")
    amount = f"{quantity_text(quantity)} {unit}" if quantity is not None and unit else _bounded_text(value.get("amount"), f"{field}.amount", maximum=100)
    result = {
        "item": item, "quantity": quantity, "unit": unit, "scalable": scalable,
        "raw": f"{amount} {item}" if scalable else raw or " ".join(part for part in (amount, item) if part),
        "amount": amount, "original_text": original,
        "notes": _bounded_text(value.get("notes"), f"{field}.notes", maximum=500),
        **flags, "evidence": _amount_evidence(value.get("evidence"), f"{field}.evidence", original=original, basis=basis),
    }
    if "_store_product_hint" in value and not trusted_store_product_hints:
        raise RecipeError("_store_product_hint is service-owned retailer evidence")
    hint = _store_product_hint(value.get("_store_product_hint"), f"{field}._store_product_hint")
    if hint is not None:
        result["_store_product_hint"] = hint
    return result


def _yield(value: Any, *, basis: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = {"original_text": value}
    if not isinstance(value, Mapping) or set(value) - {"original_text", "quantity", "unit", "evidence", "scalable"}:
        raise RecipeError("yield contains unsupported fields")
    original = _bounded_text(value.get("original_text"), "yield.original_text", maximum=500)
    result = {
        "original_text": original,
        "quantity": _quantity(value.get("quantity"), "yield.quantity"),
        "unit": _single_line(value.get("unit"), "yield.unit", maximum=80),
        "evidence": _amount_evidence(value.get("evidence"), "yield.evidence", original=original, basis=basis),
    }
    if "scalable" in value:
        if type(value["scalable"]) is not bool:
            raise RecipeError("yield.scalable must be a boolean")
        if value["scalable"] and (result["quantity"] is None or not result["unit"]):
            raise RecipeError("scalable yield requires a quantity and unit")
        result["scalable"] = value["scalable"]
    return result


def _image(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    fields = {"asset_id", "alt", "source_url", "creator", "credit", "license", "license_url", "changes"}
    if not isinstance(value, Mapping) or set(value) - fields:
        raise RecipeError("image contains unsupported fields; use one managed asset reference")
    if re.fullmatch(r"sha256:[a-f0-9]{64}", str(value.get("asset_id") or "")) is None:
        raise RecipeError("image.asset_id must be a managed sha256 identifier")
    return {key: _normalize_recipe_url(value.get(key), attribution=True, field=f"image.{key}") if key.endswith("_url") else
            _bounded_text(value.get(key), f"image.{key}", required=key == "asset_id", maximum=500)
            for key in sorted(fields)}


def recipe_source_provider(recipe: Mapping[str, Any]) -> str | None:
    """Effective source restriction, including untouched legacy documents.

    This is neither publication permission nor an external operation binding.
    """
    bindings = set()
    explicit = recipe.get("source_provider")
    if explicit is not None:
        if not isinstance(explicit, str) or explicit not in {"oda", "meny", "mathem"}:
            raise RecipeError("source_provider must be oda, meny, mathem or null")
        bindings.add(explicit)
    source = recipe.get("source")
    if isinstance(source, Mapping):
        for context in (source, source.get("original")):
            if not isinstance(context, Mapping):
                continue
            try:
                host = str(urlsplit(str(context.get("url") or "")).hostname or "").casefold().rstrip(".")
            except ValueError as exc:
                raise RecipeError("source URL hostname is invalid") from exc
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError as exc:
                raise RecipeError("source URL hostname is invalid") from exc
            for provider, domain in (("oda", "oda.com"), ("meny", "meny.no"), ("mathem", "mathem.se")):
                if host == domain or host.endswith("." + domain):
                    bindings.add(provider)
                for field in ("kind", "publisher"):
                    label = _normalized_text(context.get(field))
                    if re.match(r"^" + provider + r"(?:\b|[._-])", label) or label.removeprefix("www.").rstrip(".") == domain:
                        bindings.add(provider)
    if len(bindings) > 1:
        raise RecipeError("conflicting recipe source_provider identities")
    return next(iter(bindings), None)


def recipe_provider_problem(recipe: Mapping[str, Any], provider: str) -> str | None:
    try:
        required = recipe_source_provider(recipe)
    except RecipeError as exc:
        return str(exc)
    if required is not None and required != provider:
        return f"recipe requires {required.upper()} as the selected grocery provider; currently {provider.upper()}"
    return None


def bind_recipe_source(value: Any, *, prior: Mapping[str, Any] | None = None, provider: str | None = None) -> dict[str, Any]:
    """Derive a new document's binding from source identity and trusted context."""
    if not isinstance(value, Mapping):
        raise RecipeError("recipe must be an object")
    result = deepcopy(dict(value))
    known = recipe_source_provider(result)
    previous = recipe_source_provider(prior) if prior is not None else None
    if previous is not None:
        if "source_provider" in result and result["source_provider"] != previous:
            raise RecipeError("an update must preserve the known source_provider binding")
        if known is not None and known != previous:
            raise RecipeError("an update must preserve the known source_provider binding")
        # Keep attribution even when all caller-provided clues were relabeled.
        if result.get("source") != prior.get("source"):
            raise RecipeError("a copied or edited store recipe must preserve its source attribution")
        known = previous
    if provider is not None:
        if provider not in {"oda", "meny", "mathem"} or known not in {None, provider}:
            raise RecipeError("recipe source does not match the trusted provider")
        known = provider
    if known is not None:
        result.update(schema_version=2, source_provider=known)
    return result


def normalize_categories(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > len(RECIPE_CATEGORIES) or any(
        not isinstance(item, str) or item not in RECIPE_CATEGORIES for item in value
    ):
        raise RecipeError("categories must be a list of standard recipe categories: " + ", ".join(RECIPE_CATEGORIES))
    return sorted(set(value))


def categories_from_tags(tags: list[str]) -> list[str]:
    """Map exact source labels, preserving all original wording separately."""
    return sorted({CATEGORY_ALIASES[label] for tag in tags
                   if (label := " ".join(tag.casefold().split())) in CATEGORY_ALIASES})


def normalize_recipe(
    value: Any, *, trusted_store_product_hints: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise RecipeError("recipe must be an object")
    _check_shape(value)
    # Preserve the established unversioned text-only write contract. New typed
    # producers declare v2; supplying any v2 field also selects it explicitly.
    new_fields = bool(set(value) & {"yield", "portions_evidence", "source_provider", "image"}) or (
        isinstance(value.get("source"), Mapping) and "original" in value["source"]
    ) or any(isinstance(item, Mapping) and (set(item) & {"original_text", "evidence"} or isinstance(item.get("quantity"), Mapping)) for item in (value.get("ingredients") if isinstance(value.get("ingredients"), list) else []))
    version = value.get("schema_version", 2 if new_fields else 1)
    if type(version) is not int or version not in {1, 2}:
        raise RecipeError("unsupported recipe schema_version; supported versions are 1 and 2")
    if version == 1 and (
        set(value) & {"yield", "portions_evidence", "source_provider", "image"}
        or isinstance(value.get("source"), Mapping) and "original" in value["source"]
        or any(isinstance(item, Mapping) and set(item) & {"original_text", "evidence"} for item in (value.get("ingredients") if isinstance(value.get("ingredients"), list) else []))
    ):
        raise RecipeError("new evidence, yield, binding and image fields require recipe schema_version 2")
    cleaned = {key: child for key, child in value.items() if key not in SERVER_FIELDS and key != "recipe_ref"}
    source = _source(cleaned.get("source"), version=version)
    rights = _rights(cleaned.get("rights"), version=version)
    name = _single_line(cleaned.get("name"), "name", required=True, maximum=300)
    tags = cleaned.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 50:
        raise RecipeError("tags must be a list with at most 50 values")
    normalized_tags = [_single_line(item, f"tags[{index}]", required=True, maximum=80) for index, item in enumerate(tags)]
    result: dict[str, Any] = {
        "schema_version": version,
        "name": name,
        "language": _single_line(cleaned.get("language") or "nb-NO", "language", required=True, maximum=20),
        "tags": normalized_tags,
        "source": source,
        "rights": rights,
        "notes": _bounded_text(cleaned.get("notes"), "notes", maximum=MAX_TEXT),
    }
    if "categories" in cleaned:
        result["categories"] = normalize_categories(cleaned["categories"])
    external_snapshot = _external_snapshot(cleaned.get("external_snapshot"), source, version=version)
    if external_snapshot is not None:
        result["external_snapshot"] = external_snapshot
    if rights["storage"] == "link_only":
        if not source.get("url"):
            raise RecipeError("link_only recipes require a source URL")
        if cleaned.get("ingredients") or cleaned.get("steps"):
            raise RecipeError("link_only recipes cannot store ingredients or steps")
        result.update({"portions": None, "ingredients": [], "steps": []})
    else:
        host = urlsplit(source.get("url") or "").hostname
        normalized_host = str(host or "").casefold().rstrip(".")
        publisher = _normalized_text(source.get("publisher"))
        publisher_domain = publisher.removeprefix("www.").rstrip(".")
        kind = _normalized_text(source.get("kind"))
        kind_domain = kind.removeprefix("www.").rstrip(".")
        restricted_source = (
            any(normalized_host == domain or normalized_host.endswith(f".{domain}") for domain in ("meny.no", "oda.com", "mathem.se"))
            or re.match(r"^(meny|oda|mathem)(?:\b|[._-])", publisher) is not None
            or publisher_domain in {"meny.no", "oda.com", "mathem.se"}
            or re.match(r"^(meny|oda|mathem)(?:\b|[._-])", kind) is not None
            or kind_domain in {"meny.no", "oda.com", "mathem.se"}
        )
        if version == 1 and restricted_source and source["relationship"] not in {"adapted", "inspired_by"}:
            raise RecipeError("original Oda, Mathem or MENY content is link_only; store only an adapted or inspired recipe as full")
        portions = None if cleaned.get("portions") is None else _finite_positive(cleaned.get("portions"), "portions")
        ingredients = cleaned.get("ingredients")
        steps = cleaned.get("steps")
        if not isinstance(ingredients, list) or not 1 <= len(ingredients) <= 200:
            raise RecipeError("ingredients must contain one to 200 entries")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
            raise RecipeError("steps must contain one to 100 entries")
        result.update({
            "portions": portions,
            "ingredients": [
                _ingredient_v1(
                    item, index,
                    trusted_store_product_hints=trusted_store_product_hints,
                ) if version == 1 else
                _ingredient(
                    item, index,
                    basis="user" if source["relationship"] == "user_supplied" else "estimate" if source["relationship"] == "generated" else "unknown",
                    trusted_store_product_hints=trusted_store_product_hints,
                )
                for index, item in enumerate(ingredients)
            ],
            "steps": [_bounded_text(item, f"steps[{index}]", required=True) for index, item in enumerate(steps)],
            "times": deepcopy(cleaned.get("times")) if isinstance(cleaned.get("times"), Mapping) else None,
            "storage": _bounded_text(cleaned.get("storage"), "storage", maximum=1_000),
            "reheating": _bounded_text(cleaned.get("reheating"), "reheating", maximum=1_000),
        })
    if version == 2:
        basis = "user" if source["relationship"] == "user_supplied" else "estimate" if source["relationship"] == "generated" else "unknown"
        provider = cleaned.get("source_provider")
        if provider is not None and (not isinstance(provider, str) or provider not in {"oda", "meny", "mathem"}):
            raise RecipeError("source_provider must be oda, meny, mathem or null")
        result.update({
            "yield": _yield(cleaned.get("yield"), basis=basis),
            "portions_evidence": _evidence(cleaned.get("portions_evidence"), "portions_evidence", basis=basis),
            "source_provider": provider,
            "image": _image(cleaned.get("image")),
        })
        if (result.get("yield") or {}).get("scalable") is True:
            if result.get("portions") is None or _unresolved_evidence(result["portions_evidence"]):
                raise RecipeError("scalable yield requires known person servings and usable serving evidence")
            if any(_unresolved_evidence(evidence) for evidence in result["yield"]["evidence"].values()):
                raise RecipeError("scalable yield requires usable quantity and unit evidence")
        elif (result.get("yield") or {}).get("scalable") is False and (result.get("yield") or {}).get("evidence", {}).get("quantity", {}).get("calculation", {}).get("input_portions"):
            raise RecipeError("serving-dependent yield requires yield.scalable; reset quantity and evidence before disabling it")
        for path, evidence in recipe_evidence_fields(result).items():
            calculation = evidence.get("calculation")
            if calculation is None:
                continue
            if path.endswith(".unit"):
                raise RecipeError(f"{path}: a unit cannot carry a quantity calculation")
            actual = _evidence_value(result, path)["value"]
            if actual is None or read_quantity(calculation["input_quantity"]) * read_quantity(calculation["factor"]) != read_quantity(actual):
                raise RecipeError(f"{path}: calculation does not match the derived quantity")
            if "input_portions" in calculation and (result.get("portions") is None or read_quantity(calculation["input_portions"]) * read_quantity(calculation["factor"]) != read_quantity(result["portions"])):
                raise RecipeError(f"{path}: calculation does not match the serving factor")
    if "translations" in cleaned:
        from recipe_languages import normalize_translations
        result["translations"] = normalize_translations(cleaned["translations"], result)
    if len(_canonical(result).encode()) > MAX_RECIPE_BYTES:
        raise RecipeError("recipe is too large")
    return result


def _normalize_stored_revision(value: Mapping[str, Any], review_fields: list[str] | None = None) -> dict[str, Any]:
    token = _stored_label_review.set(review_fields if review_fields is not None else [])
    try:
        return normalize_recipe(value, trusted_store_product_hints=True)
    finally:
        _stored_label_review.reset(token)


def _stored_recipe_document(value: Any, *, review_fields: list[str] | None = None) -> dict[str, Any]:
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, TypeError, RecursionError) as exc:
        raise RecipeError("recipe bank is unavailable") from exc
    if not isinstance(decoded, Mapping):
        raise RecipeError("recipe bank is unavailable")
    try:
        normalized = _normalize_stored_revision(decoded, review_fields)
    except RecipeError as exc:
        raise RecipeError("recipe bank is unavailable") from exc
    if _canonical(normalized) != _canonical(decoded):
        raise RecipeError("recipe bank is unavailable")
    return normalized


def source_key(recipe: Mapping[str, Any]) -> str | None:
    source = recipe.get("source") if isinstance(recipe.get("source"), Mapping) else {}
    external_id = str(source.get("external_id") or "").strip()
    publisher = _normalized_text(source.get("publisher"))
    if external_id and publisher:
        return f"{publisher}:{external_id}"
    url = source.get("url")
    return str(url) if url else None


def content_fingerprint(recipe: Mapping[str, Any]) -> str:
    ingredients = recipe.get("ingredients") if isinstance(recipe.get("ingredients"), list) else []
    identity = {
        "name": _normalized_text(recipe.get("name")),
        "ingredients": sorted(_normalized_text(item.get("item") if isinstance(item, Mapping) else item) for item in ingredients),
    }
    return _hash(identity)


def recipe_key(recipe: Mapping[str, Any]) -> str:
    if recipe.get("id"):
        return f"bank:{recipe['id']}"
    source = recipe.get("source") if isinstance(recipe.get("source"), Mapping) else {}
    if source.get("publisher") and source.get("external_id"):
        return f"source:{_normalized_text(source['publisher'])}:{str(source['external_id']).strip()}"
    if source.get("url"):
        return f"source-url:{source['url']}"
    return f"content:{content_fingerprint(recipe)}"


def recipe_evidence_fields(recipe: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Stable field paths for evidence and explicit estimate acceptance."""
    result = {}
    if isinstance(recipe.get("portions_evidence"), dict):
        result["portions"] = recipe["portions_evidence"]
    if isinstance(recipe.get("yield"), Mapping):
        for key, evidence in recipe["yield"].get("evidence", {}).items():
            result[f"yield.{key}"] = evidence
    for index, ingredient in enumerate(recipe.get("ingredients", [])):
        for key, evidence in ingredient.get("evidence", {}).items():
            result[f"ingredients.{index}.{key}"] = evidence
    return result


def evidence_inputs(evidence: Any) -> list[Mapping[str, Any]]:
    if not isinstance(evidence, Mapping):
        return []
    dependency = (evidence.get("calculation") or {}).get("portions_evidence")
    return [evidence] + ([dependency] if isinstance(dependency, Mapping) else [])


def _unresolved_evidence(evidence: Any) -> bool:
    # An explicit cooking estimate is usable data, not personal acceptance.
    # Preserve its basis/assumptions through arithmetic and presentation.
    return any(item.get("basis") == "unknown" or (item.get("basis") == "estimate"
               and not item.get("assumptions") and not item.get("acceptance") and not item.get("project_review"))
               for item in evidence_inputs(evidence))


def recipe_digest(recipe: Mapping[str, Any]) -> str:
    return _hash(normalize_recipe(recipe, trusted_store_product_hints=True))


def _evidence_value(recipe: Mapping[str, Any], path: str) -> Any:
    if path == "portions":
        return {"value": recipe.get("portions"), "evidence": recipe.get("portions_evidence")}
    if path.startswith("yield."):
        value = recipe.get("yield") or {}
    else:
        index = int(path.split(".")[1])
        ingredients = recipe.get("ingredients", [])
        value = ingredients[index] if index < len(ingredients) else {}
    field = path.split(".")[-1]
    return {"item": value.get("item"), "original_text": value.get("original_text"),
            "value": value.get(field), "evidence": value.get("evidence", {}).get(field),
            **({"unit": value.get("unit")} if field == "quantity" else {})}


def _prior_evidence_paths(recipe: Mapping[str, Any], prior: Mapping[str, Any] | None, path: str) -> list[str]:
    if prior is None:
        return []
    if not path.startswith("ingredients."):
        return [path]
    index = int(path.split(".")[1])
    ingredient = recipe["ingredients"][index]
    return [f"ingredients.{old_index}.{path.split('.')[-1]}"
            for old_index, old in enumerate(prior.get("ingredients", []))
            if _normalized_text(old.get("item")) == _normalized_text(ingredient.get("item"))]


def prepare_recipe_input(value: Any, *, prior: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate caller/import authority once, separately from stored decoding."""
    prior = _normalize_stored_revision(prior) if prior is not None else None
    if prior is not None and prior["schema_version"] == 2 and isinstance(value, Mapping) and value.get("schema_version") == 1:
        raise RecipeError("an update cannot downgrade schema 2 or discard its evidence")
    if isinstance(value, Mapping) and prior is not None:
        value = deepcopy(dict(value))
        incoming = value.get("ingredients")
        previous = prior.get("ingredients")
        if isinstance(incoming, list) and isinstance(previous, list):
            previous_by_item: dict[str, list[Mapping[str, Any]]] = {}
            incoming_item_counts: dict[str, int] = {}
            for previous_ingredient in previous:
                if not isinstance(previous_ingredient, Mapping):
                    continue
                previous_by_item.setdefault(
                    _normalized_text(previous_ingredient.get("item")), [],
                ).append(previous_ingredient)
            for incoming_ingredient in incoming:
                if not isinstance(incoming_ingredient, Mapping):
                    continue
                incoming_item = incoming_ingredient.get("item") or incoming_ingredient.get("name")
                normalized_item = _normalized_text(incoming_item)
                incoming_item_counts[normalized_item] = incoming_item_counts.get(normalized_item, 0) + 1
            for index, ingredient in enumerate(incoming):
                if not isinstance(ingredient, Mapping) or "_store_product_hint" not in ingredient:
                    continue
                incoming_item = ingredient.get("item") or ingredient.get("name")
                normalized_item = _normalized_text(incoming_item)
                prior_matches = previous_by_item.get(normalized_item, [])
                prior_ingredient = (
                    prior_matches[0]
                    if len(prior_matches) == 1 and incoming_item_counts.get(normalized_item) == 1
                    else None
                )
                prior_hint = (
                    prior_ingredient.get("_store_product_hint")
                    if isinstance(prior_ingredient, Mapping) else None
                )
                if ingredient.get("_store_product_hint") != prior_hint:
                    raise RecipeError("_store_product_hint must match exact prior retailer evidence")
                ingredient = dict(ingredient)
                ingredient.pop("_store_product_hint", None)
                incoming[index] = ingredient
    value = bind_recipe_source(value, prior=prior)
    if isinstance(value, Mapping) and isinstance(value.get("source"), Mapping) and str(value["source"].get("relationship") or "").casefold() == "generated" and value.get("schema_version", 1) == 1:
        value = {**value, "schema_version": 2}
    if (isinstance(value, Mapping) and isinstance(value.get("source"), Mapping)
            and str(value["source"].get("kind") or "").strip().casefold() in {"themealdb", "wikibooks"}
            and str(value["source"].get("relationship") or "").strip().casefold() == "adapted"
            and value.get("external_snapshot") is None
            and (prior is None or prior["source"] != value["source"])):
        raise RecipeError("external adaptations without a source snapshot require an exact prior recipe")
    recipe = normalize_recipe(value)
    if prior is not None and (prior.get("yield") or {}).get("scalable") is True:
        physical_yield = recipe.get("yield") or {}
        if physical_yield.get("scalable") is not True and physical_yield.get("evidence", {}).get("quantity", {}).get("calculation", {}).get("input_portions"):
            raise RecipeError("reset yield quantity and evidence before removing yield.scalable")
    if prior is not None:
        prior_by_item: dict[str, list[Mapping[str, Any]]] = {}
        for prior_ingredient in prior.get("ingredients", []):
            prior_by_item.setdefault(
                _normalized_text(prior_ingredient.get("item")), [],
            ).append(prior_ingredient)
        recipe_item_counts: dict[str, int] = {}
        for ingredient in recipe.get("ingredients", []):
            normalized_item = _normalized_text(ingredient.get("item"))
            recipe_item_counts[normalized_item] = recipe_item_counts.get(normalized_item, 0) + 1
        for ingredient in recipe.get("ingredients", []):
            normalized_item = _normalized_text(ingredient.get("item"))
            prior_matches = prior_by_item.get(normalized_item, [])
            if len(prior_matches) != 1 or recipe_item_counts.get(normalized_item) != 1:
                continue
            prior_ingredient = prior_matches[0]
            hint = prior_ingredient.get("_store_product_hint")
            if hint is not None:
                ingredient["_store_product_hint"] = deepcopy(hint)
        recipe = normalize_recipe(
            recipe, trusted_store_product_hints=True,
        )
    if prior is not None and prior.get("schema_version") == 2 and recipe["schema_version"] != 2:
        raise RecipeError("an update cannot downgrade schema 2 or discard its evidence")
    if prior is not None and prior.get("source_provider") is not None:
        if recipe.get("source_provider") != prior["source_provider"]:
            raise RecipeError("an update must preserve the known source_provider binding")
    if prior is not None and prior["source"].get("original") is not None and recipe["source"].get("original") != prior["source"]["original"]:
        raise RecipeError("an update must preserve original source attribution")
    prior_evidence = recipe_evidence_fields(prior) if prior else {}
    for path, evidence in recipe_evidence_fields(recipe).items():
        old_paths = _prior_evidence_paths(recipe, prior, path)
        inherited = any(_evidence_value(recipe, path) == _evidence_value(prior, old_path) for old_path in old_paths)
        if (recipe["source"]["relationship"] == "generated" or prior is not None and prior["source"]["relationship"] == "generated" or not inherited and any(prior_evidence.get(old_path, {}).get("basis") == "estimate" for old_path in old_paths)) and evidence["basis"] != "estimate":
            raise RecipeError(f"{path}: an estimate cannot be relabeled as user, source or unknown evidence")
        if evidence.get("calculation") is not None and not inherited:
            raise RecipeError(f"{path}: calculation provenance is service-owned; scale an exact recipe version")
        if any(item.get("project_review") is not None for item in evidence_inputs(evidence)) and not inherited:
            raise RecipeError(f"{path}: project review requires a verified bundled import or unchanged exact field")
        if evidence.get("acceptance") is not None and not inherited:
            raise RecipeError(f"{path}: estimate acceptance is service-owned; use accept_estimates on an exact version")
        if evidence.get("basis") == "source" and not (inherited and recipe["source"] == prior["source"]):
            raise RecipeError(f"{path}: source evidence requires a trusted source import or unchanged exact version")
    return recipe


def adapt_recipe_input(value: Any, *, prior: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an authored adaptation against one exact frozen original."""
    original = normalize_recipe(prior, trusted_store_product_hints=True)
    if original["rights"]["storage"] != "full":
        raise RecipeError("link_only recipes cannot be adapted into full content")
    if not isinstance(value, Mapping) or value.get("schema_version") != 2:
        raise RecipeError("adaptation requires a complete schema_version 2 recipe")
    source = value.get("source")
    if not isinstance(source, Mapping) or source.get("relationship") != "adapted":
        raise RecipeError("adaptation source.relationship must be adapted")
    claimed_source = deepcopy(dict(source))
    claimed_source["relationship"] = original["source"]["relationship"]
    if _source(claimed_source, version=2) != original["source"]:
        raise RecipeError("adaptation must preserve exact source attribution")
    if "rights" in value and _rights(value["rights"], version=2) != original["rights"]:
        raise RecipeError("adaptation must preserve source storage rights")
    if (value.get("external_snapshot") is not None
            and value["external_snapshot"] != original.get("external_snapshot")):
        raise RecipeError("adaptation cannot replace the original source snapshot")

    candidate = deepcopy(dict(value))
    candidate.pop("translations", None)
    candidate["source"] = deepcopy(original["source"])
    candidate["rights"] = deepcopy(original["rights"])
    # Validate inherited evidence against the exact original, including its snapshot.
    candidate["external_snapshot"] = deepcopy(original.get("external_snapshot"))
    adapted = prepare_recipe_input(candidate, prior=original)
    for path, evidence in recipe_evidence_fields(adapted).items():
        current = _evidence_value(adapted, path)
        previous = [_evidence_value(original, old_path)
                    for old_path in _prior_evidence_paths(adapted, original, path)]
        if current in previous or current["value"] is None:
            continue
        if evidence["basis"] != "estimate" or not evidence.get("assumptions"):
            raise RecipeError(f"{path}: changed adaptation quantities need an estimate with assumptions")
    adapted["source"]["relationship"] = "adapted"
    # The original fetch hash describes the source page, not the authored dish.
    adapted.pop("external_snapshot", None)
    return normalize_recipe(adapted, trusted_store_product_hints=True)


def adapt_recipe_changes(changes: Any, *, prior: Mapping[str, Any], portions: Any = None) -> dict[str, Any]:
    """Apply bounded authored changes to a service-owned exact source recipe."""
    original = normalize_recipe(prior, trusted_store_product_hints=True)
    if original["schema_version"] != 2:
        raise RecipeError("change-based adaptation requires a schema_version 2 source")
    if original["rights"]["storage"] != "full":
        raise RecipeError("link_only recipes cannot be adapted into full content")
    if not isinstance(changes, Mapping) or not changes or set(changes) - {"name", "notes", "ingredients", "steps"}:
        raise RecipeError("adaptation changes support only name, notes, ingredients and steps")
    target = _finite_positive(portions, "target portions") if portions is not None else None
    candidate = (scale_recipe(original, target)
                 if target is not None and target != original.get("portions") else deepcopy(original))
    candidate.pop("translations", None)
    candidate["source"]["relationship"] = "adapted"
    # The source snapshot describes the fetched original, not the authored dish.
    candidate.pop("external_snapshot", None)
    for field in ("name", "notes"):
        if field in changes:
            candidate[field] = changes[field]
    if "steps" in changes:
        candidate["steps"] = changes["steps"]
    if "ingredients" in changes:
        edits = changes["ingredients"]
        if not isinstance(edits, list) or not edits or len(edits) > len(candidate["ingredients"]):
            raise RecipeError("adaptation ingredients must be a nonempty bounded list")
        if "steps" not in changes:
            raise RecipeError("ingredient changes require complete adapted steps")
        seen = set()
        replacements = {}
        for edit in edits:
            if not isinstance(edit, Mapping) or "index" not in edit:
                raise RecipeError("adaptation ingredient change requires an index")
            split = "replace_with" in edit
            if split:
                rows = edit["replace_with"]
                if set(edit) != {"index", "replace_with"} or not isinstance(rows, list) or not 2 <= len(rows) <= 5:
                    raise RecipeError("ingredient split needs two to five replacement ingredients")
                if any(not isinstance(row, Mapping) or set(row) != {"item", "quantity", "unit", "assumptions"} for row in rows):
                    raise RecipeError("each replacement needs item, quantity, unit and assumptions")
            elif set(edit) - {"index", "item", "assumptions", "quantity", "unit"} or not {"item", "assumptions"} <= set(edit):
                raise RecipeError("adaptation ingredient change requires index, item and assumptions")
            index = edit["index"]
            if type(index) is not int or not 0 <= index < len(candidate["ingredients"]) or index in seen:
                raise RecipeError("adaptation ingredient index must be unique and in range")
            seen.add(index)
            ingredient = candidate["ingredients"][index]
            source_text = ingredient.get("original_text") or ingredient.get("raw")
            revised = []
            for row in rows if split else [edit]:
                replacement = deepcopy(ingredient)
                replacement["item"] = _bounded_text(row["item"], f"ingredients[{index}].item", required=True, maximum=300)
                assumptions = _bounded_text(row["assumptions"], f"ingredients[{index}].assumptions", required=True, maximum=1000)
                for field in ("quantity", "unit"):
                    if field in row:
                        replacement[field] = row[field]
                replacement["scalable"] = replacement.get("quantity") is not None and replacement.get("unit") is not None
                replacement["raw"] = replacement["item"]
                replacement["evidence"] = {
                    field: {"basis": "estimate" if replacement.get(field) is not None else "unknown",
                            "input": source_text, "assumptions": assumptions}
                    for field in ("quantity", "unit")
                }
                replacement.pop("_store_product_hint", None)
                revised.append(replacement)
            replacements[index] = revised
        candidate["ingredients"] = [row for index, ingredient in enumerate(candidate["ingredients"])
                                    for row in replacements.get(index, [ingredient])]
    return normalize_recipe(candidate, trusted_store_product_hints=True)


def convert_recipe_changes(changes: Any, *, prior: Mapping[str, Any]) -> dict[str, Any]:
    """Apply bounded representation changes to a service-owned exact source recipe.

    This is translation and structuring, not a new dish: the source relationship,
    attribution, rights and snapshot stay as they are. The service edits by
    position, so an ingredient that is only renamed keeps its untouched source
    amount and evidence. A quantity or unit supplied here is the caller's reading
    and is labelled as an estimate with its assumptions; an exact alias of the
    same unit (tbsp to ss) is a pure relabel and keeps the existing evidence.
    """
    from recipe_languages import language_tag
    original = normalize_recipe(prior, trusted_store_product_hints=True)
    if original["schema_version"] != 2:
        raise RecipeError("change-based conversion requires a schema_version 2 source")
    if original["rights"]["storage"] != "full":
        raise RecipeError("link_only recipes cannot be converted into full content")
    allowed = {"language", "name", "notes", "steps", "ingredients", "estimated_portions"}
    if not isinstance(changes, Mapping) or not changes or set(changes) - allowed:
        raise RecipeError("conversion changes support only language, name, notes, steps, ingredients and estimated_portions")
    candidate = deepcopy(original)
    # A reviewed text variant is bound to the text it translated.
    candidate.pop("translations", None)
    if "language" in changes:
        candidate["language"] = language_tag(changes["language"])
    for field in ("name", "notes"):
        if field in changes:
            candidate[field] = changes[field]
    if "steps" in changes:
        candidate["steps"] = changes["steps"]
    if "estimated_portions" in changes:
        estimate = changes["estimated_portions"]
        if original.get("portions") is not None:
            raise RecipeError("estimated_portions applies only when the source servings are unknown")
        if not isinstance(estimate, Mapping) or set(estimate) != {"quantity", "assumptions"}:
            raise RecipeError("estimated_portions requires quantity and assumptions")
        _finite_positive(estimate["quantity"], "estimated_portions.quantity")
        try:
            # The same exact-quantity bounds the scaler will apply to it.
            candidate["portions"] = float(read_quantity(estimate["quantity"]))
        except ValueError as exc:
            raise RecipeError(f"estimated_portions.quantity: {exc}") from exc
        candidate["portions_evidence"] = {
            "basis": "estimate",
            "input": (original.get("yield") or {}).get("original_text") or original["portions_evidence"].get("input"),
            "assumptions": _bounded_text(estimate["assumptions"], "estimated_portions.assumptions", required=True, maximum=1000),
        }
    if "ingredients" in changes:
        edits = changes["ingredients"]
        if not isinstance(edits, list) or not edits or len(edits) > len(candidate["ingredients"]):
            raise RecipeError("conversion ingredients must be a nonempty bounded list")
        seen = set()
        for edit in edits:
            if (not isinstance(edit, Mapping) or set(edit) - {"index", "item", "notes", "quantity", "unit", "assumptions"}
                    or not set(edit) & {"item", "notes", "quantity", "unit"}):
                raise RecipeError("conversion ingredient change requires index and item, notes, quantity or unit")
            index = edit.get("index")
            if type(index) is not int or not 0 <= index < len(candidate["ingredients"]) or index in seen:
                raise RecipeError("conversion ingredient index must be unique and in range")
            seen.add(index)
            ingredient = candidate["ingredients"][index]
            source_text = ingredient.get("original_text") or ingredient.get("raw")
            if ingredient.get("quantity") is None and "item" not in edit and set(edit) & {"quantity", "unit"}:
                # An unread line still holds its whole source text as the item.
                raise RecipeError("name the ingredient with item when giving an unread line its amount")
            if "item" in edit:
                ingredient["item"] = _bounded_text(edit["item"], f"ingredients[{index}].item", required=True, maximum=300)
            if "notes" in edit:
                ingredient["notes"] = edit["notes"]
            estimated = []
            other_unit = False
            if "unit" in edit:
                previous = UNITS.get(normalized_unit(ingredient.get("unit")))
                ingredient["unit"] = edit["unit"]
                other_unit = previous is None or UNITS.get(normalized_unit(edit["unit"])) != previous
                if other_unit:
                    estimated.append("unit")
            if "quantity" in edit:
                ingredient["quantity"] = edit["quantity"]
                estimated.append("quantity")
            elif other_unit and ingredient.get("quantity") is not None:
                # The same number in another unit is another amount.
                estimated.append("quantity")
            if estimated:
                assumptions = _bounded_text(edit.get("assumptions"), f"ingredients[{index}].assumptions", required=True, maximum=1000)
                for field in estimated:
                    ingredient["evidence"][field] = {
                        "basis": "estimate", "assumptions": assumptions,
                        # Keep the import's own pointer to the source line (for example its page).
                        "input": ingredient["evidence"][field].get("input") or source_text,
                    }
            if "item" in edit or other_unit:
                # An acceptance or project review was given for the row as it
                # was; it does not carry over to a renamed or re-measured one.
                for evidence in ingredient["evidence"].values():
                    for marker in ("acceptance", "project_review"):
                        evidence.pop(marker, None)
            if set(edit) & {"item", "quantity", "unit"}:
                measured = ingredient.get("quantity") is not None and bool(normalized_unit(ingredient.get("unit")))
                if "quantity" in edit or other_unit:
                    ingredient["scalable"] = measured
                elif "item" in edit:
                    # Naming the ingredient settles an identity that awaited review.
                    ingredient["scalable"] = bool(ingredient.get("scalable")) or (
                        measured and normalized_unit(ingredient.get("unit")) in UNITS)
                # The display text is rebuilt from the edited row, and a store's
                # product suggestion was made for the original line.
                ingredient["raw"] = None
                ingredient.pop("amount", None)
                ingredient.pop("_store_product_hint", None)
    return normalize_recipe(candidate, trusted_store_product_hints=True)


def validate_recipe_image(recipe: Mapping[str, Any], assets: Any, *, prior: Mapping[str, Any] | None = None) -> None:
    """Validate a newly attached cover; existing text remains usable without it."""
    image = recipe.get("image") or {}
    old_image = (prior or {}).get("image") or {}
    asset_id = image.get("asset_id")
    if asset_id is not None and asset_id != old_image.get("asset_id"):
        from recipe_assets import RecipeAssetError
        try:
            assets.read(asset_id)
        except RecipeAssetError as exc:
            raise RecipeError("new recipe image must reference an available managed asset") from exc


ESTIMATE_CONFIRMATION = "I accept these exact recipe estimates and their stated assumptions."


def accept_recipe_estimates(recipe: Mapping[str, Any], digest: Any, fields: Any, statement: Any) -> dict[str, Any]:
    result = normalize_recipe(recipe, trusted_store_product_hints=True)
    if digest != recipe_digest(result):
        raise RecipeError("estimate acceptance needs the exact current recipe_digest")
    if statement != ESTIMATE_CONFIRMATION:
        raise RecipeError("estimate acceptance requires the explicit current-user confirmation statement")
    if not isinstance(fields, list) or not 1 <= len(fields) <= 402 or any(not isinstance(field, str) for field in fields) or len(set(fields)) != len(fields):
        raise RecipeError("estimate_fields must name a nonempty unique bounded list of exact fields")
    evidence = recipe_evidence_fields(result)
    for path in fields:
        if path not in evidence or evidence[path].get("basis") != "estimate":
            raise RecipeError("only existing estimated fields can be accepted")
        evidence[path]["acceptance"] = {"recipe_digest": digest, "statement": statement}
    return result


def scale_recipe(recipe: Mapping[str, Any], portions: Any | None = None, *, original_batch: bool = False) -> dict[str, Any]:
    result = deepcopy(dict(recipe))
    was_original_batch = result.pop("original_batch", False)
    if portions is None and was_original_batch is True:
        original_batch = True
    if (result.get("rights") or {}).get("storage") != "full":
        raise RecipeError("link_only recipes cannot be materialized into a menu")
    base = None if result.get("portions") is None else _finite_positive(result["portions"], "portions")
    if original_batch and portions is not None:
        raise RecipeError("choose either one original batch or target person portions")
    target = base if portions is None else _finite_positive(portions, "target portions")
    if base is None and portions is not None:
        raise RecipeError("unknown portions: resolve person servings explicitly before scaling")
    missing = [path for path, evidence in recipe_evidence_fields(result).items() if _unresolved_evidence(evidence)]
    if portions is not None and any(path == "portions" or path.startswith("ingredients.") for path in missing):
        raise RecipeError("unresolved quantity evidence before scaling: " + ", ".join(missing))
    if base is None:
        missing.insert(0, "portions")
    try:
        factor = Fraction(1) if base is None else read_quantity(target) / read_quantity(base)
        quantity_json(factor)
    except ValueError as exc:
        raise RecipeError(f"portion scaling factor must be positive and finite within exact quantity limits: {exc}") from exc
    scaled = []
    requirements = []
    version = result.get("schema_version", 1)
    for index, value in enumerate(result.get("ingredients", [])):
        item = deepcopy(dict(value))
        amount = item.get("quantity")
        if item.get("scalable") is True:
            try:
                source_quantity = read_quantity(amount, legacy_float=version == 1)
                quantity = quantity_json(source_quantity * factor)
            except ValueError as exc:
                raise RecipeError(f"scaled ingredient quantity: {exc}") from exc
            amount = quantity
            item["quantity"] = quantity if version == 2 else float(source_quantity * factor)
            display = quantity_text(quantity) if version == 2 else _format_number(item["quantity"])
            item["amount"] = f"{display} {item['unit']}"
            item["raw"] = f"{item['amount']} {item['item']}"
            if version == 2 and factor != 1:
                evidence = item["evidence"]["quantity"]
                previous = evidence.get("calculation", {})
                serving_evidence = deepcopy(result["portions_evidence"])
                serving_evidence.pop("calculation", None)
                # A replacement starts at the current recipe servings; only this
                # ingredient's own calculation can retain an earlier serving base.
                evidence["calculation"] = {
                    "operation": "portion_scale",
                    "input_quantity": previous.get("input_quantity", quantity_json(source_quantity)),
                    "factor": quantity_json(read_quantity(previous.get("factor", 1)) * factor),
                    "input_portions": previous.get("input_portions", quantity_json(read_quantity(base) / read_quantity(previous.get("factor", 1)))),
                    "portions_evidence": previous.get("portions_evidence", serving_evidence),
                }
        if item.get("scalable") is not True and not item.get("optional", False):
            path = f"ingredients.{index}.quantity" if amount is None else f"ingredients.{index}.unit"
            if path not in missing:
                missing.append(path)
        reason = "person_servings_unknown" if base is None and not original_batch else (
            "serving_evidence_needs_input" if "portions" in missing and not original_batch else
            "non_scalable_quantity_unresolved" if item.get("scalable") is not True else
            "ingredient_evidence_needs_input" if any(f"ingredients.{index}.{key}" in missing for key in ("quantity", "unit")) else None
        )
        scaled.append(item)
        requirement = {
            "query": item.get("item"), "item": item.get("item"),
            "quantity": amount, "unit": item.get("unit"),
            "optional": item.get("optional", False), "pantry": item.get("pantry", False),
            "scalable": item.get("scalable") is True and reason is None,
        }
        if item.get("_store_product_hint") is not None:
            requirement["_store_product_hint"] = deepcopy(item["_store_product_hint"])
        if reason:
            requirement["unresolved_reason"] = reason
        requirements.append(requirement)
    physical_yield = result.get("yield") or {}
    if physical_yield.get("scalable") is True and base is not None and factor != 1:
        evidence = physical_yield["evidence"]["quantity"]
        if not any(path.startswith("yield.") for path in missing):
            try:
                source_quantity = read_quantity(physical_yield["quantity"])
                physical_yield["quantity"] = quantity_json(source_quantity * factor)
                previous = evidence.get("calculation", {})
                serving_evidence = deepcopy(result["portions_evidence"])
                serving_evidence.pop("calculation", None)
                evidence["calculation"] = {
                    "operation": "portion_scale",
                    "input_quantity": previous.get("input_quantity", quantity_json(source_quantity)),
                    "factor": quantity_json(read_quantity(previous.get("factor", 1)) * factor),
                    "input_portions": previous.get("input_portions", quantity_json(read_quantity(base) / read_quantity(previous.get("factor", 1)))),
                    "portions_evidence": previous.get("portions_evidence", serving_evidence),
                }
            except ValueError as exc:
                raise RecipeError(f"scaled yield quantity: {exc}") from exc
    elif factor != 1 and physical_yield.get("evidence", {}).get("quantity", {}).get("calculation", {}).get("input_portions"):
        raise RecipeError("yield scaling was disabled: reset its quantity and evidence or restore yield.scalable")
    result["ingredients"] = scaled
    result["portions"] = target
    if version == 2 and factor != 1:
        previous = result["portions_evidence"].get("calculation", {})
        result["portions_evidence"]["calculation"] = {
            "operation": "portion_scale",
            "input_quantity": previous.get("input_quantity", quantity_json(read_quantity(base))),
            "factor": quantity_json(read_quantity(previous.get("factor", 1)) * factor),
        }
    if base is not None:
        result["scaled_from_portions"] = base
    result["recipe_key"] = recipe_key(result)
    if result.get("id"):
        result["recipe_ref"] = {"id": result["id"], "revision": result["revision"]}
    if original_batch:
        result["original_batch"] = True
    result["shopping_requirements"] = requirements
    result["readiness"] = {"scaling_ready": not missing, "missing_decisions": missing}
    return result


class RecipeStore:
    """Open SQLite only for recipe operations so provider paths stay independent."""

    def __init__(self, path: Path | str, household: str):
        self.path = Path(path)
        self.household = str(household)

    @property
    def assets(self):
        from recipe_assets import RecipeAssets
        return RecipeAssets(self.path.parent / "recipe-assets")

    @staticmethod
    def _metadata(connection: sqlite3.Connection) -> dict[str, str] | None:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'"
        ).fetchone()
        if not exists:
            return None
        return dict(connection.execute(
            "SELECT key, value FROM metadata WHERE key IN ('household', 'schema_version', 'discovery_namespace')"
        ).fetchall())

    @staticmethod
    def _create_v1_schema(connection: sqlite3.Connection) -> None:
        statements = (
            "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            """CREATE TABLE recipes (
                id TEXT PRIMARY KEY, revision INTEGER NOT NULL, status TEXT NOT NULL,
                name TEXT NOT NULL, search_text TEXT NOT NULL, source_key TEXT,
                content_fingerprint TEXT NOT NULL, content_hash TEXT NOT NULL,
                document TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                created_via TEXT NOT NULL)""",
            "CREATE UNIQUE INDEX recipes_source_key ON recipes(source_key) WHERE source_key IS NOT NULL",
            "CREATE INDEX recipes_search ON recipes(status, name)",
            "CREATE INDEX recipes_fingerprint ON recipes(content_fingerprint)",
            """CREATE TABLE revisions (
                recipe_id TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
                document TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY (recipe_id, revision))""",
            """CREATE TABLE idempotency (
                key TEXT PRIMARY KEY, operation TEXT NOT NULL, request_hash TEXT NOT NULL,
                response_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
        )
        for statement in statements:
            connection.execute(statement)

    def _migrate_v1_to_v2(self, connection: sqlite3.Connection) -> None:
        namespace = secrets.token_urlsafe(12)
        connection.execute("""CREATE TABLE discovery_snapshots (
            discovery_ref TEXT PRIMARY KEY, snapshot_key TEXT NOT NULL UNIQUE, document TEXT NOT NULL,
            source_identity TEXT, content_hash TEXT NOT NULL, attribution_digest TEXT NOT NULL,
            created_at TEXT NOT NULL, renewed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            document_bytes INTEGER NOT NULL)""")
        connection.execute(
            "CREATE INDEX discovery_snapshots_expiry ON discovery_snapshots(expires_at)"
        )
        connection.execute("""CREATE TABLE discovery_bindings (
            destination TEXT NOT NULL, discovery_ref TEXT NOT NULL,
            snapshot_key TEXT NOT NULL, status TEXT NOT NULL,
            recipe_id TEXT, recipe_revision INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY(destination, discovery_ref))""")
        connection.execute(
            "CREATE INDEX discovery_bindings_pin ON discovery_bindings(discovery_ref, status)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX discovery_bindings_builtin_revision "
            "ON discovery_bindings(destination, recipe_id, recipe_revision) "
            "WHERE destination='builtin' AND status='confirmed'"
        )
        connection.execute(
            "CREATE UNIQUE INDEX discovery_bindings_confirmed_snapshot "
            "ON discovery_bindings(destination, snapshot_key) WHERE status='confirmed'"
        )
        connection.execute(
            "INSERT INTO metadata(key, value) VALUES('discovery_namespace', ?)", (namespace,)
        )
        cursor = connection.execute(
            "UPDATE metadata SET value='2' WHERE key='schema_version' AND value='1'"
        )
        if cursor.rowcount != 1:
            raise RecipeError("recipe bank migration could not advance schema version")

    def _migrate_v2_to_v3(self, connection: sqlite3.Connection) -> None:
        connection.execute("""CREATE TABLE library_operations (
            operation_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('create','conditional_update','archive','delete','favorite','label','migration')),
            library_id TEXT NOT NULL,
            discovery_ref TEXT,
            target_recipe_id TEXT,
            request_digest TEXT NOT NULL,
            request_metadata TEXT,
            idempotency_key TEXT,
            status TEXT NOT NULL CHECK(status IN ('pending','confirmed','failed','uncertain')),
            source_identity TEXT,
            snapshot_digest TEXT,
            result_metadata TEXT,
            provider_recipe_id TEXT,
            provider_version TEXT,
            error_code TEXT,
            error_text TEXT,
            dispatched_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        connection.execute(
            "CREATE UNIQUE INDEX library_operations_discovery "
            "ON library_operations(library_id, discovery_ref, kind) WHERE discovery_ref IS NOT NULL"
        )
        connection.execute(
            "CREATE UNIQUE INDEX library_operations_idempotency "
            "ON library_operations(library_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        connection.execute(
            "CREATE INDEX library_operations_status ON library_operations(status, updated_at)"
        )
        connection.execute(
            "CREATE INDEX library_operations_source ON library_operations(library_id, source_identity, snapshot_digest)"
        )
        connection.execute("""CREATE TABLE library_mappings (
            library_id TEXT NOT NULL,
            source_identity TEXT NOT NULL,
            snapshot_digest TEXT NOT NULL,
            recipe_id TEXT NOT NULL,
            version TEXT,
            operation_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(library_id, source_identity, snapshot_digest),
            UNIQUE(library_id, recipe_id),
            FOREIGN KEY(operation_id) REFERENCES library_operations(operation_id)
        )""")
        connection.execute("""CREATE TABLE library_connection_controls (
            library_id TEXT PRIMARY KEY,
            disabled_at TEXT NOT NULL
        )""")
        cursor = connection.execute(
            "UPDATE metadata SET value='3' WHERE key='schema_version' AND value='2'"
        )
        if cursor.rowcount != 1:
            raise RecipeError("recipe bank migration could not advance schema version")

    def _migrate_v3_to_v4(self, connection: sqlite3.Connection) -> None:
        connection.execute("""CREATE TABLE recipe_favorites (
            library_id TEXT NOT NULL CHECK(library_id = 'builtin'),
            recipe_id TEXT NOT NULL,
            is_favorite INTEGER NOT NULL CHECK(is_favorite IN (0, 1)),
            favorite_revision INTEGER NOT NULL CHECK(favorite_revision >= 1),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(library_id, recipe_id),
            FOREIGN KEY(recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        )""")
        connection.execute(
            "CREATE INDEX recipe_favorites_state ON recipe_favorites(library_id, is_favorite)"
        )
        cursor = connection.execute(
            "UPDATE metadata SET value='4' WHERE key='schema_version' AND value='3'"
        )
        if cursor.rowcount != 1:
            raise RecipeError("recipe bank migration could not advance schema version")

    def _migrate_v4_to_v5(self, connection: sqlite3.Connection) -> None:
        connection.execute("""CREATE TABLE migration_plans (
            plan_id TEXT PRIMARY KEY, digest TEXT NOT NULL, preview TEXT NOT NULL,
            created_at TEXT NOT NULL, expires_at TEXT NOT NULL
        )""")
        connection.execute("""CREATE TABLE migration_items (
            plan_id TEXT NOT NULL REFERENCES migration_plans(plan_id) ON DELETE CASCADE,
            item_id INTEGER NOT NULL, frozen TEXT NOT NULL, progress TEXT NOT NULL,
            PRIMARY KEY(plan_id, item_id)
        )""")
        connection.execute("""CREATE TABLE migration_mappings (
            source_library TEXT NOT NULL, source_id TEXT NOT NULL,
            destination_library TEXT NOT NULL, source_version TEXT NOT NULL,
            document_digest TEXT NOT NULL, destination_ref TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(source_library, source_id, destination_library)
        )""")
        if connection.execute(
            "UPDATE metadata SET value='5' WHERE key='schema_version' AND value='4'"
        ).rowcount != 1:
            raise RecipeError("recipe bank migration could not advance schema version")

    def _schema(self, connection: sqlite3.Connection) -> None:
        metadata = self._metadata(connection)
        if metadata is None:
            self._create_v1_schema(connection)
            connection.executemany(
                "INSERT INTO metadata(key, value) VALUES(?,?)",
                (("household", self.household), ("schema_version", "1")),
            )
            metadata = {"household": self.household, "schema_version": "1"}
        if metadata.get("household") not in {None, self.household}:
            raise RecipeError("recipe bank belongs to a different household")
        version = metadata.get("schema_version")
        if version is None:
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES('schema_version', '1')"
            )
            version = "1"
        if version not in {"1", "2", "3", "4", "5", "6", "7", "8"}:
            raise RecipeError("recipe bank schema is newer than this meal concierge")
        row = connection.execute("SELECT value FROM metadata WHERE key='household'").fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES('household', ?)", (self.household,)
            )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(recipes)")}
        if "created_via" not in columns:
            connection.execute(
                "ALTER TABLE recipes ADD COLUMN created_via TEXT NOT NULL DEFAULT 'hermes'"
            )
        if version == "1":
            self._migrate_v1_to_v2(connection)
            version = "2"
        if version == "2":
            self._migrate_v2_to_v3(connection)
            version = "3"
        if version == "3":
            self._migrate_v3_to_v4(connection)
            version = "4"
        if version == "4":
            self._migrate_v4_to_v5(connection)
            version = "5"
        if version == "5":
            connection.execute("""CREATE TABLE recipe_entry_metadata (
                recipe_id TEXT PRIMARY KEY REFERENCES recipes(id) ON DELETE CASCADE,
                entry_origin TEXT NOT NULL,
                pack_id TEXT, pack_recipe_id TEXT, pack_version TEXT, baseline_hash TEXT,
                UNIQUE(pack_id, pack_recipe_id))""")
            connection.execute("INSERT INTO recipe_entry_metadata(recipe_id, entry_origin) SELECT id, 'unknown' FROM recipes")
            connection.execute("UPDATE metadata SET value='6' WHERE key='schema_version'")
            version = "6"
        if version == "6":
            # Existing revisions do not distinguish a publisher status change
            # from a local one. Leave them unclaimed and preserve their old
            # conservative interpretation on the first subsequent import.
            connection.execute("""CREATE TABLE recipe_pack_status (
                recipe_id TEXT PRIMARY KEY REFERENCES recipes(id) ON DELETE CASCADE,
                applied_revision INTEGER NOT NULL CHECK(applied_revision >= 1),
                local_status INTEGER NOT NULL CHECK(local_status IN (0, 1)))""")
            connection.execute("UPDATE metadata SET value='7' WHERE key='schema_version'")
            version = "7"
        if version == "7":
            connection.execute("""CREATE TABLE pack_deletions (
                entry_origin TEXT NOT NULL, pack_id TEXT NOT NULL, pack_recipe_id TEXT NOT NULL,
                source_digest TEXT NOT NULL, deletion_id TEXT NOT NULL,
                PRIMARY KEY(pack_id,pack_recipe_id))""")
            connection.execute("UPDATE metadata SET value='8' WHERE key='schema_version'")
        namespace = connection.execute(
            "SELECT value FROM metadata WHERE key='discovery_namespace'"
        ).fetchone()
        if namespace is None or re.fullmatch(r"[A-Za-z0-9_-]{16}", namespace[0]) is None:
            raise RecipeError("recipe bank discovery namespace is invalid")

    @staticmethod
    def _v1_digest(connection: sqlite3.Connection) -> str:
        digest = hashlib.sha256()
        for table, order in (
            ("metadata", "key"),
            ("recipes", "id"),
            ("revisions", "recipe_id, revision"),
            ("idempotency", "key"),
        ):
            digest.update(table.encode())
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(_canonical(list(row)).encode())
        return digest.hexdigest()

    @staticmethod
    def _v2_digest(connection: sqlite3.Connection) -> str:
        digest = hashlib.sha256()
        for table, order in (
            ("metadata", "key"),
            ("recipes", "id"),
            ("revisions", "recipe_id, revision"),
            ("idempotency", "key"),
            ("discovery_snapshots", "discovery_ref"),
            ("discovery_bindings", "destination, discovery_ref"),
        ):
            digest.update(table.encode())
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(_canonical(list(row)).encode())
        return digest.hexdigest()

    @staticmethod
    def _v3_digest(connection: sqlite3.Connection) -> str:
        digest = hashlib.sha256()
        for table, order in (
            ("metadata", "key"),
            ("recipes", "id"),
            ("revisions", "recipe_id, revision"),
            ("idempotency", "key"),
            ("discovery_snapshots", "discovery_ref"),
            ("discovery_bindings", "destination, discovery_ref"),
            ("library_operations", "operation_id"),
            ("library_mappings", "library_id, source_identity, snapshot_digest"),
            ("library_connection_controls", "library_id"),
        ):
            digest.update(table.encode())
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(_canonical(list(row)).encode())
        return digest.hexdigest()

    @staticmethod
    def _v4_digest(connection: sqlite3.Connection) -> str:
        digest = hashlib.sha256()
        for table, order in (
            ("metadata", "key"),
            ("recipes", "id"),
            ("revisions", "recipe_id, revision"),
            ("idempotency", "key"),
            ("discovery_snapshots", "discovery_ref"),
            ("discovery_bindings", "destination, discovery_ref"),
            ("library_operations", "operation_id"),
            ("library_mappings", "library_id, source_identity, snapshot_digest"),
            ("library_connection_controls", "library_id"),
            ("recipe_favorites", "library_id, recipe_id"),
        ):
            digest.update(table.encode())
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(_canonical(list(row)).encode())
        return digest.hexdigest()

    def _validate_v1_backup(
        self, backup: Path, current: sqlite3.Connection
    ) -> None:
        if not backup.is_file():
            raise RecipeError("existing recipe v1 backup is invalid")
        try:
            source = sqlite3.connect(
                f"{backup.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            try:
                if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RecipeError("existing recipe v1 backup is invalid")
                metadata = dict(source.execute(
                    "SELECT key, value FROM metadata WHERE key IN ('household', 'schema_version')"
                ).fetchall())
                if (
                    metadata.get("household") != self.household
                    or metadata.get("schema_version") != "1"
                ):
                    raise RecipeError("existing recipe v1 backup is invalid")
                source.execute("SELECT 1 FROM recipes LIMIT 1").fetchone()
                source.execute("SELECT 1 FROM revisions LIMIT 1").fetchone()
                source.execute("SELECT 1 FROM idempotency LIMIT 1").fetchone()
                if self._v1_digest(source) != self._v1_digest(current):
                    raise RecipeError("existing recipe v1 backup is stale")
            finally:
                source.close()
        except sqlite3.Error as exc:
            raise RecipeError("existing recipe v1 backup is invalid") from exc
        if backup.stat().st_mode & 0o777 != 0o600:
            raise RecipeError("existing recipe v1 backup is not private")

    def _backup_v1(self, connection: sqlite3.Connection) -> None:
        backup = self.path.with_name("recipes-v1.backup.sqlite3")
        if backup.exists():
            self._validate_v1_backup(backup, connection)
            return
        created = False
        try:
            descriptor = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            created = True
            source = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            destination = sqlite3.connect(str(backup), timeout=2.0)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            os.chmod(backup, 0o600)
            self._validate_v1_backup(backup, connection)
        except Exception:
            if created and backup.exists():
                backup.unlink()
            raise

    def _validate_v2_backup(self, backup: Path, current: sqlite3.Connection) -> None:
        try:
            backup_status = backup.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("existing recipe v2 backup is invalid") from exc
        if not stat.S_ISREG(backup_status.st_mode):
            raise RecipeError("existing recipe v2 backup is invalid")
        try:
            live_status = self.path.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        if (backup_status.st_dev, backup_status.st_ino) == (live_status.st_dev, live_status.st_ino):
            raise RecipeError("existing recipe v2 backup is invalid")
        try:
            source = sqlite3.connect(
                f"{backup.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            try:
                if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RecipeError("existing recipe v2 backup is invalid")
                metadata = dict(source.execute(
                    "SELECT key, value FROM metadata WHERE key IN ('household', 'schema_version')"
                ).fetchall())
                if metadata != {"household": self.household, "schema_version": "2"}:
                    raise RecipeError("existing recipe v2 backup is invalid")
                if self._v2_digest(source) != self._v2_digest(current):
                    raise RecipeError("existing recipe v2 backup is stale")
            finally:
                source.close()
        except sqlite3.Error as exc:
            raise RecipeError("existing recipe v2 backup is invalid") from exc
        if backup_status.st_mode & 0o777 != 0o600:
            raise RecipeError("existing recipe v2 backup is not private")

    def _backup_v2(self, connection: sqlite3.Connection) -> None:
        backup = self.path.with_name("recipes-v2.backup.sqlite3")
        try:
            backup.stat(follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            self._validate_v2_backup(backup, connection)
            return
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".recipes-v2.backup.", suffix=".sqlite3", dir=backup.parent
        )
        temporary = Path(temporary_name)
        try:
            os.close(descriptor)
            source = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            destination = sqlite3.connect(str(temporary), timeout=2.0)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            os.chmod(temporary, 0o600)
            self._validate_v2_backup(temporary, connection)
            with temporary.open("rb") as copied:
                os.fsync(copied.fileno())
            try:
                os.link(temporary, backup, follow_symlinks=False)
            except FileExistsError:
                self._validate_v2_backup(backup, connection)
            directory_descriptor = os.open(backup.parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    def _validate_v3_backup(self, backup: Path, current: sqlite3.Connection) -> None:
        try:
            backup_status = backup.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("existing recipe v3 backup is invalid") from exc
        if not stat.S_ISREG(backup_status.st_mode):
            raise RecipeError("existing recipe v3 backup is invalid")
        try:
            live_status = self.path.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        if (backup_status.st_dev, backup_status.st_ino) == (live_status.st_dev, live_status.st_ino):
            raise RecipeError("existing recipe v3 backup is invalid")
        try:
            source = sqlite3.connect(
                f"{backup.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            try:
                if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RecipeError("existing recipe v3 backup is invalid")
                metadata = dict(source.execute(
                    "SELECT key, value FROM metadata WHERE key IN ('household', 'schema_version')"
                ).fetchall())
                if metadata != {"household": self.household, "schema_version": "3"}:
                    raise RecipeError("existing recipe v3 backup is invalid")
                if self._v3_digest(source) != self._v3_digest(current):
                    raise RecipeError("existing recipe v3 backup is stale")
            finally:
                source.close()
        except sqlite3.Error as exc:
            raise RecipeError("existing recipe v3 backup is invalid") from exc
        if backup_status.st_mode & 0o777 != 0o600:
            raise RecipeError("existing recipe v3 backup is not private")

    def _backup_v3(self, connection: sqlite3.Connection) -> None:
        backup = self.path.with_name("recipes-v3.backup.sqlite3")
        try:
            backup.stat(follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            self._validate_v3_backup(backup, connection)
            return
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".recipes-v3.backup.", suffix=".sqlite3", dir=backup.parent
        )
        temporary = Path(temporary_name)
        try:
            os.close(descriptor)
            source = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            destination = sqlite3.connect(str(temporary), timeout=2.0)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            os.chmod(temporary, 0o600)
            self._validate_v3_backup(temporary, connection)
            with temporary.open("rb") as copied:
                os.fsync(copied.fileno())
            try:
                os.link(temporary, backup, follow_symlinks=False)
            except FileExistsError:
                self._validate_v3_backup(backup, connection)
            directory_descriptor = os.open(backup.parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    def _validate_v4_backup(self, backup: Path, current: sqlite3.Connection) -> None:
        try:
            backup_status = backup.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("existing recipe v4 backup is invalid") from exc
        if not stat.S_ISREG(backup_status.st_mode):
            raise RecipeError("existing recipe v4 backup is invalid")
        try:
            live_status = self.path.stat(follow_symlinks=False)
        except OSError as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        if (backup_status.st_dev, backup_status.st_ino) == (live_status.st_dev, live_status.st_ino):
            raise RecipeError("existing recipe v4 backup is invalid")
        try:
            source = sqlite3.connect(
                f"{backup.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            try:
                if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RecipeError("existing recipe v4 backup is invalid")
                metadata = dict(source.execute(
                    "SELECT key, value FROM metadata WHERE key IN ('household', 'schema_version')"
                ).fetchall())
                if metadata != {"household": self.household, "schema_version": "4"}:
                    raise RecipeError("existing recipe v4 backup is invalid")
                if self._v4_digest(source) != self._v4_digest(current):
                    raise RecipeError("existing recipe v4 backup is stale")
            finally:
                source.close()
        except sqlite3.Error as exc:
            raise RecipeError("existing recipe v4 backup is invalid") from exc
        if backup_status.st_mode & 0o777 != 0o600:
            raise RecipeError("existing recipe v4 backup is not private")

    def _backup_v4(self, connection: sqlite3.Connection) -> None:
        backup = self.path.with_name("recipes-v4.backup.sqlite3")
        try:
            backup.stat(follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            self._validate_v4_backup(backup, connection)
            return
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".recipes-v4.backup.", suffix=".sqlite3", dir=backup.parent
        )
        temporary = Path(temporary_name)
        try:
            os.close(descriptor)
            source = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0
            )
            destination = sqlite3.connect(str(temporary), timeout=2.0)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            os.chmod(temporary, 0o600)
            self._validate_v4_backup(temporary, connection)
            with temporary.open("rb") as copied:
                os.fsync(copied.fileno())
            try:
                os.link(temporary, backup, follow_symlinks=False)
            except FileExistsError:
                self._validate_v4_backup(backup, connection)
            directory_descriptor = os.open(backup.parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    def _backup_before_pack_migration(self, connection, version):
        """Pin the entire prior bank, including identities and uncertain operations."""
        backup = self.path.with_name(f"recipes-v{version}.backup.sqlite3")
        def fingerprint(db):
            total = hashlib.sha256()
            for statement in db.iterdump():
                total.update(statement.encode() + b"\x00")
            return total.digest()
        def validate(path):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise RecipeError("pre-migration recipe backup must be a private regular file")
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as prior:
                if prior.execute("PRAGMA quick_check").fetchone() != ("ok",) or fingerprint(prior) != fingerprint(connection):
                    raise RecipeError("pre-migration recipe backup differs from the current bank")
        if backup.exists() or backup.is_symlink():
            validate(backup)
            return
        descriptor, name = tempfile.mkstemp(dir=self.path.parent, prefix=".recipe-migration-")
        os.close(descriptor)
        temporary = Path(name)
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(str(temporary))) as dest:
                    src.backup(dest)
            validate(temporary)
            with temporary.open("rb") as source:
                os.fsync(source.fileno())
            os.link(temporary, backup, follow_symlinks=False)
            directory = os.open(backup.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def _connect(self, target: str | None = None, *, restore: bool = False) -> sqlite3.Connection:
        if target is None:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            existed = self.path.exists()
            connection = sqlite3.connect(str(self.path), timeout=2.0)
            os.chmod(self.path, 0o600)
        else:
            connection = sqlite3.connect(target, timeout=2.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=2000")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            metadata = self._metadata(connection)
            if restore and existed:
                if metadata is None or metadata.get("household") != self.household or metadata.get("schema_version") != "8":
                    raise RecipeError("private restore requires the current household bank schema")
                # Restoring private recipes must not migrate or expire unrelated
                # operations, discoveries, mappings or household metadata.
                connection.commit()
                return connection
            if metadata is not None:
                if metadata.get("household") not in {None, self.household}:
                    raise RecipeError("recipe bank belongs to a different household")
                if metadata.get("schema_version") not in {None, "1", "2", "3", "4", "5", "6", "7", "8"}:
                    raise RecipeError("recipe bank schema is newer than this meal concierge")
            recipes_exist = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recipes'"
            ).fetchone()
            nonempty_v1 = (
                target is None
                and existed
                and metadata is not None
                and metadata.get("schema_version") in {None, "1"}
                and recipes_exist is not None
                and connection.execute("SELECT 1 FROM recipes LIMIT 1").fetchone() is not None
            )
            if nonempty_v1:
                self._backup_v1(connection)
            nonempty_v2 = (
                target is None
                and existed
                and metadata is not None
                and metadata.get("schema_version") == "2"
                and any(
                    connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
                    for table in (
                        "recipes", "revisions", "idempotency",
                        "discovery_snapshots", "discovery_bindings",
                    )
                )
            )
            if nonempty_v2:
                self._backup_v2(connection)
            nonempty_v3 = (
                target is None
                and existed
                and metadata is not None
                and metadata.get("schema_version") == "3"
                and any(
                    connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
                    for table in (
                        "recipes", "revisions", "idempotency",
                        "discovery_snapshots", "discovery_bindings",
                        "library_operations", "library_mappings", "library_connection_controls",
                    )
                )
            )
            if nonempty_v3:
                self._backup_v3(connection)
            if (target is None and existed and metadata is not None
                and metadata.get("schema_version") == "4"
                and any(connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                        for table in ("recipes", "revisions", "idempotency", "discovery_snapshots",
                                      "discovery_bindings", "library_operations", "library_mappings",
                                      "library_connection_controls", "recipe_favorites"))):
                self._backup_v4(connection)
            if target is None and existed and metadata and metadata.get("schema_version") in {"6", "7"}:
                self._backup_before_pack_migration(connection, metadata["schema_version"])
            self._schema(connection)
            self._ensure_search_index(connection)
            if restore:
                connection.commit()
                return connection
            from recipe_migration import cleanup
            cleanup(connection)
            self._cleanup_library_data(connection)
            self._cleanup_discoveries(connection)
            connection.commit()
            return connection
        except Exception:
            connection.rollback()
            connection.close()
            raise

    @contextmanager
    def _connection(self, *, restore: bool = False):
        connection = self._connect(restore=restore)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _idempotency_key(value: Any) -> str | None:
        if value is None or value == "":
            return None
        return _bounded_text(value, "idempotency_key", required=True, maximum=200)

    @staticmethod
    def _search_text(recipe: Mapping[str, Any]) -> str:
        source = recipe.get("source") if isinstance(recipe.get("source"), Mapping) else {}
        return " ".join(_normalized_text(value) for value in [recipe.get("name"), source.get("title"), *(recipe.get("tags") or []), *(recipe.get("categories") or []), *(row.get("item") for row in recipe.get("ingredients", []) if isinstance(row, Mapping)), source.get("publisher"), source.get("author")] if value)

    def _ensure_search_index(self, connection):
        # Derived data only. The schema, backfill, triggers and marker commit
        # together; interruption retries without rewriting documents or history.
        if connection.execute("SELECT 1 FROM metadata WHERE key='search_index' AND value='2'").fetchone():
            return
        for row in connection.execute("SELECT id,document FROM recipes ORDER BY id"):
            connection.execute("UPDATE recipes SET search_text=? WHERE id=?",
                               (self._search_text(json.loads(row[1])), row[0]))
        connection.execute("CREATE VIRTUAL TABLE IF NOT EXISTS recipe_search USING fts5(search_text, tokenize='trigram')")
        connection.execute("INSERT INTO recipe_search(rowid,search_text) SELECT rowid,search_text FROM recipes")
        connection.execute("""CREATE TRIGGER recipe_search_insert AFTER INSERT ON recipes BEGIN
            INSERT INTO recipe_search(rowid,search_text) VALUES(new.rowid,new.search_text); END""")
        connection.execute("""CREATE TRIGGER recipe_search_delete AFTER DELETE ON recipes BEGIN
            DELETE FROM recipe_search WHERE rowid=old.rowid; END""")
        connection.execute("""CREATE TRIGGER recipe_search_update AFTER UPDATE OF search_text ON recipes BEGIN
            UPDATE recipe_search SET search_text=new.search_text WHERE rowid=new.rowid; END""")
        connection.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('search_index','2')")

    @staticmethod
    def _favorite_state(connection: sqlite3.Connection, recipe_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT is_favorite, favorite_revision, created_at, updated_at "
            "FROM recipe_favorites WHERE library_id='builtin' AND recipe_id=?",
            (recipe_id,),
        ).fetchone()
        if row is None:
            return {
                "library_id": "builtin",
                "is_favorite": False,
                "favorite_revision": 0,
                "favorite_created_at": None,
                "favorite_updated_at": None,
            }
        return {
            "library_id": "builtin",
            "is_favorite": bool(row["is_favorite"]),
            "favorite_revision": row["favorite_revision"],
            "favorite_created_at": row["created_at"],
            "favorite_updated_at": row["updated_at"],
        }

    @classmethod
    def _entry_metadata(cls, connection: sqlite3.Connection, recipe_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT m.*, r.content_hash FROM recipe_entry_metadata m JOIN recipes r ON r.id=m.recipe_id WHERE m.recipe_id=?",
            (recipe_id,),
        ).fetchone()
        if row is None:
            return {"entry_origin": "unknown", "pack": None, "locally_modified": False}
        pack = None
        if row["entry_origin"] in {"bundled", "collection"}:
            pack = {"pack_id": row["pack_id"], "recipe_id": row["pack_recipe_id"],
                    "version": row["pack_version"], "baseline_hash": row["baseline_hash"]}
        return {"entry_origin": row["entry_origin"], "pack": pack,
                "locally_modified": pack is not None and row["content_hash"] != row["baseline_hash"]}

    @classmethod
    def _record(
        cls,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        created: bool | None = None,
    ) -> dict[str, Any]:
        legacy_labels: list[str] = []
        result = _stored_recipe_document(row["document"], review_fields=legacy_labels)
        result.update({
            "recipe_digest": _hash(result),
            "id": row["id"], "revision": row["revision"], "status": row["status"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "created_via": row["created_via"],
            "content_fingerprint": row["content_fingerprint"], "recipe_key": f"bank:{row['id']}",
            "library_recipe_ref": {
                "library_id": "builtin", "recipe_id": row["id"], "version": str(row["revision"]),
            },
        })
        if legacy_labels:
            result["label_review"] = {"fields": sorted(set(legacy_labels)), "expected_revision": row["revision"],
                                      "next": "Update this recipe at the indicated revision with corrected single-line labels."}
        favorite = cls._favorite_state(connection, row["id"])
        result.update({key: favorite[key] for key in ("library_id", "is_favorite", "favorite_revision")})
        result.update(cls._entry_metadata(connection, row["id"]))
        if created is not None:
            result["created"] = created
        return result

    def _idem(self, connection: sqlite3.Connection, key: str | None, operation: str, request_hash: str) -> dict[str, Any] | None:
        if not key:
            return None
        row = connection.execute("SELECT operation, request_hash, response_json FROM idempotency WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["request_hash"] != request_hash:
            raise _ReplayConflict("idempotency key was already used with different content")
        try:
            decoded = json.loads(row["response_json"])
        except (json.JSONDecodeError, TypeError, RecursionError) as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        if not isinstance(decoded, Mapping):
            raise RecipeError("recipe bank is unavailable")
        result = dict(decoded)
        reference = result.get("library_recipe_ref")
        result_recipe_id = result.get("id")
        if isinstance(reference, Mapping) and reference.get("library_id") == "builtin":
            result_recipe_id = reference.get("recipe_id")
        if isinstance(result_recipe_id, str) and connection.execute(
            "SELECT 1 FROM recipes WHERE id=?", (result_recipe_id,)
        ).fetchone() is None:
            raise _ReplayConflict("idempotency key belongs to a permanently deleted recipe")
        result["idempotent"] = True
        result["created"] = False
        if isinstance(result_recipe_id, str):
            result.update(self._entry_metadata(connection, result_recipe_id))
        return result

    @staticmethod
    def _store_idem(connection: sqlite3.Connection, key: str | None, operation: str, request_hash: str, response: Mapping[str, Any]) -> None:
        if key:
            connection.execute(
                "INSERT INTO idempotency(key, operation, request_hash, response_json, created_at) VALUES(?,?,?,?,?)",
                (key, operation, request_hash, _canonical(response), _now()),
            )

    @staticmethod
    def _snapshot_parts(
        recipe: Mapping[str, Any], source_identity: str | None = None, *,
        trusted_store_product_hints: bool = False,
    ) -> tuple[dict[str, Any], str, str, str]:
        document = normalize_recipe(
            recipe, trusted_store_product_hints=trusted_store_product_hints,
        )
        qualified_identity = source_identity
        source_identity = qualified_identity or source_key(document)
        source = document.get("source") or {}
        if qualified_identity is None and source.get("publisher") and source.get("external_id"):
            # Preserve the established frozen-snapshot digest format. Its full
            # attribution digest already distinguishes case-sensitive IDs.
            source_identity = f"{_normalized_text(source['publisher'])}:{_normalized_text(source['external_id'])}"
        if not source_identity:
            raise RecipeError("discovered recipes require an exact source identity")
        stable_document = deepcopy(document)
        snapshot = stable_document.get("external_snapshot")
        if isinstance(snapshot, dict):
            snapshot.pop("fetched_at", None)
        content_hash = _hash({
            key: value for key, value in stable_document.items()
            if key not in {"source", "rights", "external_snapshot"}
        })
        attribution_digest = _hash({
            "source": stable_document.get("source"),
            "rights": stable_document.get("rights"),
            "external_snapshot": stable_document.get("external_snapshot"),
        })
        snapshot_key = _hash({
            "source_identity": source_identity,
            "content_hash": content_hash,
            "attribution_digest": attribution_digest,
        })
        return document, snapshot_key, content_hash, attribution_digest

    @staticmethod
    def _expiry(current: datetime | None = None) -> str:
        return ((current or datetime.now(timezone.utc)) + timedelta(days=DISCOVERY_TTL_DAYS)).isoformat()

    @staticmethod
    def _destination(value: Any) -> str:
        destination = _bounded_text(value, "discovery destination", required=True, maximum=63)
        if DISCOVERY_DESTINATION_PATTERN.fullmatch(destination or "") is None:
            raise RecipeError("discovery destination is invalid")
        return destination

    def _discovery_ref(self, connection: sqlite3.Connection, value: Any) -> str:
        ref = _bounded_text(value, "discovery_ref", required=True, maximum=200)
        match = re.fullmatch(
            r"discovery:v1:([A-Za-z0-9_-]{16}):([A-Za-z0-9_-]{16,64})", ref or ""
        )
        namespace = connection.execute(
            "SELECT value FROM metadata WHERE key='discovery_namespace'"
        ).fetchone()
        if match is None or namespace is None or match.group(1) != namespace[0]:
            raise RecipeError("discovery reference was not found")
        return ref

    def _resolved_snapshot(self, connection: sqlite3.Connection, ref: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM discovery_snapshots WHERE discovery_ref=?", (ref,)
        ).fetchone()
        active_pin = connection.execute(
            "SELECT 1 FROM discovery_bindings WHERE discovery_ref=? AND status IN ('pending','uncertain') "
            "UNION ALL SELECT 1 FROM library_operations WHERE discovery_ref=? "
            "AND status IN ('pending','uncertain') LIMIT 1",
            (ref, ref),
        ).fetchone()
        if row is None or (row["expires_at"] <= _now() and active_pin is None):
            raise RecipeError("discovery reference was not found")
        recipe = _stored_recipe_document(row["document"])
        identity = row["source_identity"]
        qualified = identity if isinstance(identity, str) and identity.startswith(("import:v1:", "adapt:v1:")) else None
        _, snapshot_key, content_hash, attribution_digest = self._snapshot_parts(
            recipe, qualified, trusted_store_product_hints=True,
        )
        if (
            snapshot_key != row["snapshot_key"]
            or content_hash != row["content_hash"]
            or attribution_digest != row["attribution_digest"]
        ):
            raise RecipeError("recipe bank is unavailable")
        return {
            "recipe": recipe,
            "recipe_digest": _hash(recipe),
            "discovery_ref": row["discovery_ref"],
            "content_hash": row["content_hash"],
            "attribution_digest": row["attribution_digest"],
            "expires_at": row["expires_at"],
            "source_identity": identity,
        }

    @staticmethod
    def _library_operation(row: sqlite3.Row, *, created: bool = False, claimed: bool = False) -> dict[str, Any]:
        reference = None
        try:
            request_metadata = json.loads(row["request_metadata"]) if row["request_metadata"] else {}
            if not isinstance(request_metadata, Mapping) or request_metadata.get("status") not in {"active", "draft"}:
                raise RecipeError("recipe library journal is unavailable")
            if row["result_metadata"]:
                reference = validate_library_recipe_ref(json.loads(row["result_metadata"]))
        except (json.JSONDecodeError, TypeError, RecipeLibraryError) as exc:
            raise RecipeError("recipe library journal is unavailable") from exc
        result = {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "library_id": row["library_id"],
            "discovery_ref": row["discovery_ref"],
            "target_recipe_id": row["target_recipe_id"],
            "request_digest": row["request_digest"],
            "idempotency_key": row["idempotency_key"],
            "requested_status": request_metadata["status"],
            "provider_progress": deepcopy(request_metadata.get("provider_progress", {})),
            "status": row["status"],
            "source_identity": row["source_identity"],
            "snapshot_digest": row["snapshot_digest"],
            "library_recipe_ref": reference,
            "error_code": row["error_code"],
            "error": row["error_text"],
            "dispatched_at": row["dispatched_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "created": created,
            "claimed": claimed,
        }
        return result

    @staticmethod
    def _favorite_operation(
        row: sqlite3.Row, *, created: bool = False, claimed: bool = False
    ) -> dict[str, Any]:
        try:
            request_metadata = json.loads(row["request_metadata"])
            if (
                not isinstance(request_metadata, Mapping)
                or set(request_metadata) - {"is_favorite", "expected_favorite_revision"}
                or not isinstance(request_metadata.get("is_favorite"), bool)
            ):
                raise RecipeError("recipe library journal is unavailable")
            expected = _favorite_revision(
                request_metadata.get("expected_favorite_revision"),
                "expected_favorite_revision",
            )
            reference = validate_library_recipe_ref({
                "library_id": row["library_id"],
                "recipe_id": row["target_recipe_id"],
                "version": row["provider_version"],
            })
            favorite_result = None
            if row["result_metadata"]:
                raw_result = json.loads(row["result_metadata"])
                if (
                    not isinstance(raw_result, Mapping)
                    or set(raw_result) - {
                        "library_id", "library_recipe_ref", "is_favorite",
                        "favorite_revision", "idempotent", "reconciled",
                    }
                    or raw_result.get("library_id") != row["library_id"]
                    or not isinstance(raw_result.get("is_favorite"), bool)
                ):
                    raise RecipeError("recipe library journal is unavailable")
                returned = validate_library_recipe_ref(
                    raw_result.get("library_recipe_ref")
                )
                if (
                    returned["library_id"] != row["library_id"]
                    or returned["recipe_id"] != row["target_recipe_id"]
                ):
                    raise RecipeError("recipe library journal is unavailable")
                favorite_result = dict(raw_result)
                favorite_result["library_recipe_ref"] = returned
                if "favorite_revision" in favorite_result:
                    favorite_result["favorite_revision"] = _favorite_revision(
                        favorite_result["favorite_revision"], "favorite_revision"
                    )
                for name in ("idempotent", "reconciled"):
                    if name in favorite_result and not isinstance(
                        favorite_result[name], bool
                    ):
                        raise RecipeError("recipe library journal is unavailable")
            if row["status"] == "confirmed" and favorite_result is None:
                raise RecipeError("recipe library journal is unavailable")
        except (json.JSONDecodeError, TypeError, RecipeLibraryError) as exc:
            raise RecipeError("recipe library journal is unavailable") from exc
        return {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "library_id": row["library_id"],
            "target_recipe_id": row["target_recipe_id"],
            "request_digest": row["request_digest"],
            "idempotency_key": row["idempotency_key"],
            "requested_is_favorite": request_metadata["is_favorite"],
            "expected_favorite_revision": expected,
            "status": row["status"],
            "library_recipe_ref": reference,
            "result": favorite_result,
            "error_code": row["error_code"],
            "error": row["error_text"],
            "dispatched_at": row["dispatched_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "created": created,
            "claimed": claimed,
        }

    @staticmethod
    def _label_operation(
        row: sqlite3.Row, *, created: bool = False, claimed: bool = False
    ) -> dict[str, Any]:
        try:
            metadata = json.loads(row["request_metadata"])
            if not isinstance(metadata, Mapping) or metadata.get("action") not in {
                "create",
                "apply",
                "remove",
            }:
                raise RecipeError("recipe library journal is unavailable")
            action = metadata["action"]
            label_ref = None
            recipe_ref = None
            name = None
            normalized_name = None
            expected = None
            if action == "create":
                if set(metadata) != {"action", "name", "normalized_name"}:
                    raise RecipeError("recipe library journal is unavailable")
                name, normalized_name = normalize_label_name(metadata.get("name"))
                if normalized_name != metadata.get("normalized_name") or row["target_recipe_id"] is not None:
                    raise RecipeError("recipe library journal is unavailable")
            else:
                if set(metadata) - {
                    "action",
                    "library_label_ref",
                    "expected_label_revision",
                }:
                    raise RecipeError("recipe library journal is unavailable")
                label_ref = validate_library_label_ref(metadata.get("library_label_ref"))
                if label_ref["library_id"] != row["library_id"]:
                    raise RecipeError("recipe library journal is unavailable")
                recipe_ref = validate_library_recipe_ref({
                    "library_id": row["library_id"],
                    "recipe_id": row["target_recipe_id"],
                    "version": row["provider_version"],
                })
                expected = _favorite_revision(
                    metadata.get("expected_label_revision"),
                    "expected_label_revision",
                )
            label_result = None
            if row["result_metadata"]:
                raw_result = json.loads(row["result_metadata"])
                if (
                    not isinstance(raw_result, Mapping)
                    or set(raw_result) - {
                        "library_id",
                        "library_label_ref",
                        "name",
                        "normalized_name",
                        "library_recipe_ref",
                        "present",
                        "idempotent",
                        "reconciled",
                    }
                    or raw_result.get("library_id") != row["library_id"]
                ):
                    raise RecipeError("recipe library journal is unavailable")
                returned_label = validate_library_label_ref(
                    raw_result.get("library_label_ref")
                )
                if returned_label["library_id"] != row["library_id"]:
                    raise RecipeError("recipe library journal is unavailable")
                returned_name, returned_normalized = normalize_label_name(
                    raw_result.get("name")
                )
                if returned_normalized != raw_result.get("normalized_name"):
                    raise RecipeError("recipe library journal is unavailable")
                label_result = dict(raw_result)
                label_result.update({
                    "library_label_ref": returned_label,
                    "name": returned_name,
                    "normalized_name": returned_normalized,
                })
                if action == "create":
                    if returned_normalized != normalized_name or any(
                        key in label_result for key in ("library_recipe_ref", "present")
                    ):
                        raise RecipeError("recipe library journal is unavailable")
                else:
                    returned_recipe = validate_library_recipe_ref(
                        raw_result.get("library_recipe_ref")
                    )
                    if (
                        returned_recipe["library_id"] != row["library_id"]
                        or returned_recipe["recipe_id"] != row["target_recipe_id"]
                        or returned_label["label_id"] != label_ref["label_id"]
                        or raw_result.get("present") != (action == "apply")
                    ):
                        raise RecipeError("recipe library journal is unavailable")
                    label_result["library_recipe_ref"] = returned_recipe
                    if not isinstance(label_result.get("present"), bool):
                        raise RecipeError("recipe library journal is unavailable")
                for key in ("idempotent", "reconciled"):
                    if key in label_result and not isinstance(label_result[key], bool):
                        raise RecipeError("recipe library journal is unavailable")
            if row["status"] == "confirmed" and label_result is None:
                raise RecipeError("recipe library journal is unavailable")
        except (json.JSONDecodeError, TypeError, RecipeLibraryError) as exc:
            raise RecipeError("recipe library journal is unavailable") from exc
        return {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "action": action,
            "library_id": row["library_id"],
            "target_recipe_id": row["target_recipe_id"],
            "request_digest": row["request_digest"],
            "idempotency_key": row["idempotency_key"],
            "library_recipe_ref": recipe_ref,
            "library_label_ref": label_ref,
            "name": name,
            "normalized_name": normalized_name,
            "expected_label_revision": expected,
            "status": row["status"],
            "result": label_result,
            "error_code": row["error_code"],
            "error": row["error_text"],
            "dispatched_at": row["dispatched_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "created": created,
            "claimed": claimed,
        }

    @staticmethod
    def _lifecycle_operation(
        row: sqlite3.Row, *, created: bool = False, claimed: bool = False
    ) -> dict[str, Any]:
        kind = row["kind"]
        if kind not in {"conditional_update", "archive", "delete"}:
            raise RecipeError("recipe library journal is unavailable")
        try:
            metadata = json.loads(row["request_metadata"])
            action = "update" if kind == "conditional_update" else kind
            if not isinstance(metadata, Mapping) or metadata.get("action") != action:
                raise RecipeError("recipe library journal is unavailable")
            reference = validate_library_recipe_ref({
                "library_id": row["library_id"],
                "recipe_id": row["target_recipe_id"],
                "version": row["provider_version"],
            })
            if "version" not in reference:
                raise RecipeError("recipe library journal is unavailable")
            provider_principal = _bounded_text(
                metadata.get("provider_principal"),
                "recipe library provider principal",
                required=True,
                maximum=300,
            )
            provider_binding = _bounded_text(
                metadata.get("provider_binding"),
                "recipe library provider binding",
                required=True,
                maximum=64,
            )
            if re.fullmatch(r"[a-f0-9]{64}", provider_binding or "") is None:
                raise RecipeError("recipe library journal is unavailable")
            replacement = None
            name = None
            current_archived = None
            requested_archived = None
            if kind == "conditional_update":
                if set(metadata) != {
                    "action", "provider_binding", "provider_principal",
                    "replacement",
                }:
                    raise RecipeError("recipe library journal is unavailable")
                replacement = normalize_recipe(metadata.get("replacement"))
            elif kind == "archive":
                if set(metadata) != {
                    "action", "provider_binding", "provider_principal", "name",
                    "current_archived", "requested_archived",
                }:
                    raise RecipeError("recipe library journal is unavailable")
                name = _bounded_text(
                    metadata.get("name"), "recipe library recipe name",
                    required=True, maximum=300,
                )
                current_archived = metadata.get("current_archived")
                requested_archived = metadata.get("requested_archived")
                if not isinstance(current_archived, bool) or not isinstance(
                    requested_archived, bool
                ):
                    raise RecipeError("recipe library journal is unavailable")
            else:
                if set(metadata) - {"recovery_of"} != {
                    "action", "provider_binding", "provider_principal", "name",
                }:
                    raise RecipeError("recipe library journal is unavailable")
                if "recovery_of" in metadata and re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", str(metadata["recovery_of"])) is None:
                    raise RecipeError("recipe library journal is unavailable")
                name = _bounded_text(
                    metadata.get("name"), "recipe library recipe name",
                    required=True, maximum=300,
                )
            if re.fullmatch(r"[a-f0-9]{64}", row["snapshot_digest"] or "") is None:
                raise RecipeError("recipe library journal is unavailable")
            result_metadata = None
            if row["result_metadata"]:
                raw_result = json.loads(row["result_metadata"])
                if not isinstance(raw_result, Mapping):
                    raise RecipeError("recipe library journal is unavailable")
                result_reference = validate_library_recipe_ref(
                    raw_result.get("library_recipe_ref")
                )
                if (
                    result_reference["library_id"] != row["library_id"]
                    or result_reference["recipe_id"] != row["target_recipe_id"]
                    or (
                        kind in {"conditional_update", "archive"}
                        and "version" not in result_reference
                    )
                ):
                    raise RecipeError("recipe library journal is unavailable")
                if kind == "conditional_update":
                    if set(raw_result) != {"library_recipe_ref", "updated"} or raw_result.get("updated") is not True:
                        raise RecipeError("recipe library journal is unavailable")
                elif kind == "archive":
                    if (
                        set(raw_result) != {"library_recipe_ref", "archived"}
                        or raw_result.get("archived") is not requested_archived
                    ):
                        raise RecipeError("recipe library journal is unavailable")
                elif set(raw_result) != {"library_recipe_ref", "deleted"} or raw_result.get("deleted") is not True:
                    raise RecipeError("recipe library journal is unavailable")
                result_metadata = dict(raw_result)
                result_metadata["library_recipe_ref"] = result_reference
            if row["status"] == "confirmed" and result_metadata is None:
                raise RecipeError("recipe library journal is unavailable")
            created_at = datetime.fromisoformat(row["created_at"])
            if created_at.tzinfo is None:
                raise ValueError
        except (
            json.JSONDecodeError, TypeError, ValueError, RecipeLibraryError,
        ) as exc:
            raise RecipeError("recipe library journal is unavailable") from exc
        result = {
            "operation_id": row["operation_id"],
            "confirmation_id": (
                row["operation_id"] if kind in {"archive", "delete"} else None
            ),
            "kind": kind,
            "action": action,
            "library_id": row["library_id"],
            "target_recipe_id": row["target_recipe_id"],
            "library_recipe_ref": reference,
            "request_digest": row["request_digest"],
            "idempotency_key": row["idempotency_key"],
            "snapshot_digest": row["snapshot_digest"],
            "provider_principal": provider_principal,
            "provider_binding": provider_binding,
            "replacement": replacement,
            "name": name,
            "current_archived": current_archived,
            "requested_archived": requested_archived,
            "status": row["status"],
            "result": result_metadata,
            "error_code": row["error_code"],
            "error": row["error_text"],
            "dispatched_at": row["dispatched_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "created": created,
            "claimed": claimed,
        }
        if kind in {"archive", "delete"}:
            result["expires_at"] = (
                created_at + LIBRARY_LIFECYCLE_CONFIRMATION_TTL
            ).isoformat()
        if kind == "delete" and "recovery_of" in metadata:
            result["recovery_of"] = metadata["recovery_of"]
        return result

    @classmethod
    def _operation(
        cls, row: sqlite3.Row, *, created: bool = False, claimed: bool = False
    ) -> dict[str, Any]:
        if row["kind"] == "favorite":
            return cls._favorite_operation(row, created=created, claimed=claimed)
        if row["kind"] == "label":
            return cls._label_operation(row, created=created, claimed=claimed)
        if row["kind"] in {"conditional_update", "archive", "delete"}:
            return cls._lifecycle_operation(row, created=created, claimed=claimed)
        return cls._library_operation(row, created=created, claimed=claimed)

    def _cleanup_library_data(self, connection: sqlite3.Connection) -> None:
        confirmation_cutoff = (
            datetime.now(timezone.utc) - LIBRARY_LIFECYCLE_CONFIRMATION_TTL
        ).isoformat()
        connection.execute(
            "UPDATE library_operations SET status='failed', "
            "error_code='confirmation_expired', "
            "error_text='recipe lifecycle confirmation expired', updated_at=? "
            "WHERE kind IN ('archive','delete') AND status='pending' "
            "AND dispatched_at IS NULL AND created_at <= ?",
            (_now(), confirmation_cutoff),
        )
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=FAILED_LIBRARY_OPERATION_TTL_DAYS)
        ).isoformat()
        connection.execute(
            "DELETE FROM library_operations WHERE status='failed' "
            "AND kind!='migration' AND (idempotency_key IS NULL OR idempotency_key NOT LIKE 'mig:%') AND (error_code IS NULL OR error_code!='recipe_deleted') AND updated_at <= ?",
            (cutoff,),
        )

    def discovery_save_replay(self, discovery_ref: Any, library_id: str) -> bool:
        """Whether this exact destination already has a terminal/dispatched save."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT status, dispatched_at, error_code FROM library_operations WHERE library_id=? AND discovery_ref=? AND kind='create'",
                (library_id, discovery_ref),
            ).fetchone()
            retryable = (row is not None and library_id == "builtin" and row["status"] == "failed"
                         and row["error_code"] in {"builtin_rejected", "source_conflict"})
            return row is not None and not retryable and (row["status"] in {"confirmed", "failed", "uncertain"} or row["dispatched_at"] is not None)

    def has_library_save(self, discovery_ref: Any, library_id: str, idempotency_key: Any) -> bool:
        """A prior create authorizes only its exact replay, validated by begin_library_create."""
        key = self._idempotency_key(idempotency_key)
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM library_operations WHERE library_id=? AND kind='create' "
                "AND (discovery_ref=? OR idempotency_key=?) LIMIT 1",
                (library_id, discovery_ref, key),
            ).fetchone() is not None

    def begin_library_create(
        self,
        discovery_ref: Any,
        library_id: Any,
        *,
        status: Any = "active",
        idempotency_key: Any = None,
    ) -> dict[str, Any]:
        ref = _bounded_text(discovery_ref, "discovery_ref", required=True, maximum=200)
        try:
            library = validate_library_id(library_id)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if status not in {"active", "draft"}:
            raise RecipeError("recipe status must be active or draft")
        key = self._idempotency_key(idempotency_key)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                ref = self._discovery_ref(connection, ref)
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?", (library,)
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                def resume_builtin(row):
                    if (library != "builtin" or row["status"] != "failed"
                            or row["error_code"] not in {"builtin_rejected", "source_conflict"}):
                        return None
                    result = self._library_operation(row)
                    if result["requested_status"] != status:
                        raise RecipeError("retry the exact built-in save status")
                    # The save has definite local rollback/source-conflict semantics.
                    # Resolve again, and retain its exact identity and snapshot.
                    self._resolved_snapshot(connection, ref)
                    connection.execute(
                        "UPDATE library_operations SET status='pending', dispatched_at=NULL, "
                        "idempotency_key=?, error_code=NULL, error_text=NULL, updated_at=? "
                        "WHERE operation_id=?", (key, _now(), row["operation_id"]))
                    return self._library_operation(connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?", (row["operation_id"],)).fetchone())
                if key is not None:
                    keyed = connection.execute(
                        "SELECT * FROM library_operations WHERE library_id=? AND idempotency_key=?",
                        (library, key),
                    ).fetchone()
                    if keyed is not None:
                        if keyed["error_code"] == "recipe_deleted":
                            raise RecipeError(
                                "idempotency key was already used for a permanently deleted recipe"
                            )
                        keyed_result = self._library_operation(keyed)
                        if keyed["kind"] != "create" or keyed_result["requested_status"] != status:
                            raise RecipeError(
                                "idempotency key was already used for another library operation"
                            )
                        if keyed["discovery_ref"] == ref:
                            return resume_builtin(keyed) or keyed_result
                        snapshot = connection.execute(
                            "SELECT snapshot_key, source_identity FROM discovery_snapshots "
                            "WHERE discovery_ref=?",
                            (ref,),
                        ).fetchone()
                        if snapshot is None:
                            raise RecipeError("discovery reference was not found")
                        request_digest = _hash({
                            "kind": "create",
                            "library_id": library,
                            "snapshot_digest": snapshot["snapshot_key"],
                            "status": status,
                        })
                        if (
                            keyed["request_digest"] != request_digest
                            or keyed["source_identity"] != snapshot["source_identity"]
                            or keyed["snapshot_digest"] != snapshot["snapshot_key"]
                        ):
                            raise RecipeError(
                                "idempotency key was already used for another library operation"
                            )
                        return keyed_result
                existing = connection.execute(
                    "SELECT * FROM library_operations WHERE library_id=? AND discovery_ref=? AND kind='create'",
                    (library, ref),
                ).fetchone()
                if existing is not None:
                    if existing["error_code"] == "recipe_deleted":
                        raise RecipeError(
                            "the external recipe previously saved from this discovery "
                            "reference was permanently deleted"
                        )
                    if resumed := resume_builtin(existing):
                        return resumed
                    if key is not None:
                        raise RecipeError(
                            "discovery was already saved with a different idempotency key"
                        )
                    return self._library_operation(existing)
                resolved = self._resolved_snapshot(connection, ref)
                snapshot = connection.execute(
                    "SELECT snapshot_key, source_identity FROM discovery_snapshots WHERE discovery_ref=?",
                    (ref,),
                ).fetchone()
                if snapshot is None:
                    raise RecipeError("discovery reference was not found")
                # Migration and discovery saves share the same external write
                # boundary. Never bypass an unresolved or already copied exact
                # origin merely by choosing the ordinary discovery-save tool.
                from recipe_migration import origin, digest
                exact_origin = origin(resolved["recipe"])
                migrated = None if exact_origin is None else connection.execute(
                    "SELECT status FROM library_operations WHERE kind='migration' "
                    "AND library_id=? AND json_extract(request_metadata, '$.origin_identity')=? "
                    "AND status IN ('pending','uncertain','confirmed') LIMIT 1",
                    (library, digest(exact_origin)),
                ).fetchone()
                if migrated is not None:
                    raise RecipeError(
                        "this exact source has a pending, uncertain or confirmed migration; "
                        "inspect/resume that plan and use its exact destination mapping"
                    )
                request_digest = _hash({
                    "kind": "create",
                    "library_id": library,
                    "snapshot_digest": snapshot["snapshot_key"],
                    "status": status,
                })
                mapped = connection.execute(
                    "SELECT operation_id FROM library_mappings WHERE library_id=? "
                    "AND source_identity=? AND snapshot_digest=?",
                    (library, snapshot["source_identity"], snapshot["snapshot_key"]),
                ).fetchone()
                if mapped is not None:
                    prior = connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (mapped["operation_id"],),
                    ).fetchone()
                    if prior is None or prior["status"] != "confirmed":
                        raise RecipeError("recipe library journal is unavailable")
                    self._cleanup_library_data(connection)
                    if connection.execute("SELECT COUNT(*) FROM library_operations").fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                        raise RecipeError("recipe library operation journal is full")
                    operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                    timestamp = _now()
                    connection.execute("""INSERT INTO library_operations(
                        operation_id, kind, library_id, discovery_ref, target_recipe_id,
                        request_digest, request_metadata, idempotency_key, status, source_identity, snapshot_digest,
                        result_metadata, provider_recipe_id, provider_version, error_code, error_text,
                        dispatched_at, created_at, updated_at
                    ) VALUES(?, 'create', ?, ?, NULL, ?, ?, ?, 'confirmed', ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)""", (
                        operation_id, library, ref, request_digest,
                        _canonical({"status": status}), key,
                        snapshot["source_identity"], snapshot["snapshot_key"], prior["result_metadata"],
                        prior["provider_recipe_id"], prior["provider_version"], prior["dispatched_at"],
                        timestamp, timestamp,
                    ))
                    return self._library_operation(connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?", (operation_id,)
                    ).fetchone())
                conflict = connection.execute(
                    "SELECT 1 FROM library_operations WHERE library_id=? AND source_identity=? "
                    "AND snapshot_digest != ? AND status IN ('pending','confirmed','uncertain') LIMIT 1",
                    (library, snapshot["source_identity"], snapshot["snapshot_key"]),
                ).fetchone()
                if library != "builtin" and conflict is not None:
                    raise RecipeError("source identity has different content in the selected recipe library")
                self._cleanup_library_data(connection)
                if connection.execute("SELECT COUNT(*) FROM library_operations").fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                reserved_mappings = connection.execute(
                    "SELECT COUNT(*) FROM library_mappings"
                ).fetchone()[0] + connection.execute(
                    "SELECT COUNT(*) FROM library_operations WHERE kind='create' "
                    "AND status IN ('pending','uncertain')"
                ).fetchone()[0]
                if reserved_mappings >= MAX_LIBRARY_MAPPINGS:
                    raise RecipeError("recipe library mapping journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status, source_identity, snapshot_digest,
                    result_metadata, provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, 'create', ?, ?, NULL, ?, ?, ?, 'pending', ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, ?, ?)""", (
                    operation_id, library, ref, request_digest, _canonical({"status": status}), key,
                    snapshot["source_identity"], snapshot["snapshot_key"], timestamp, timestamp,
                ))
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation_id,)
                ).fetchone()
                result = self._library_operation(row, created=True)
                result["snapshot"] = resolved["recipe"]
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def begin_library_favorite(
        self,
        library_recipe_ref: Any,
        is_favorite: Any,
        *,
        expected_favorite_revision: Any = None,
        idempotency_key: Any,
    ) -> dict[str, Any]:
        try:
            reference = validate_library_recipe_ref(library_recipe_ref)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if reference["library_id"] == "builtin":
            raise RecipeError("external favorite journal requires an external library")
        if not isinstance(is_favorite, bool):
            raise RecipeError("is_favorite must be true or false")
        expected = _favorite_revision(
            expected_favorite_revision, "expected_favorite_revision"
        )
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        request_metadata = {"is_favorite": is_favorite}
        if expected is not None:
            request_metadata["expected_favorite_revision"] = expected
        request_digest = _hash({
            "kind": "favorite",
            "library_id": reference["library_id"],
            "recipe_id": reference["recipe_id"],
            **request_metadata,
        })
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?",
                    (reference["library_id"],),
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                keyed = connection.execute(
                    "SELECT * FROM library_operations WHERE idempotency_key=?",
                    (key,),
                ).fetchall()
                if keyed:
                    if len(keyed) != 1:
                        raise RecipeError(
                            "idempotency key was already used with different content"
                        )
                    keyed = keyed[0]
                    if (
                        keyed["kind"] != "favorite"
                        or keyed["library_id"] != reference["library_id"]
                        or keyed["target_recipe_id"] != reference["recipe_id"]
                        or keyed["request_digest"] != request_digest
                    ):
                        raise RecipeError(
                            "idempotency key was already used for another library operation"
                        )
                    return self._favorite_operation(keyed)
                self._cleanup_library_data(connection)
                active = connection.execute(
                    "SELECT 1 FROM library_operations WHERE kind IN "
                    "('conditional_update','archive','delete','favorite','label') "
                    "AND library_id=? AND target_recipe_id=? "
                    "AND status IN ('pending','uncertain') LIMIT 1",
                    (reference["library_id"], reference["recipe_id"]),
                ).fetchone()
                if active is not None:
                    raise RecipeError(
                        "another favorite operation for this exact external recipe is "
                        "pending or uncertain; retry its original idempotency key"
                    )
                if connection.execute(
                    "SELECT COUNT(*) FROM library_operations"
                ).fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status,
                    source_identity, snapshot_digest, result_metadata,
                    provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, 'favorite', ?, NULL, ?, ?, ?, ?, 'pending',
                    NULL, NULL, NULL, ?, ?, NULL, NULL, NULL, ?, ?)""", (
                    operation_id, reference["library_id"], reference["recipe_id"],
                    request_digest, _canonical(request_metadata), key,
                    reference["recipe_id"], reference.get("version"), timestamp,
                    timestamp,
                ))
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
                return self._favorite_operation(row, created=True)
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def begin_library_label_create(
        self, library_id: Any, name: Any, *, idempotency_key: Any
    ) -> dict[str, Any]:
        try:
            library = validate_library_id(library_id, allow_builtin=False)
            display, normalized_name = normalize_label_name(name)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        metadata = {
            "action": "create",
            "name": display,
            "normalized_name": normalized_name,
        }
        digest = _hash({"kind": "label", "library_id": library, **metadata})
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?",
                    (library,),
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                keyed = connection.execute(
                    "SELECT * FROM library_operations WHERE idempotency_key=?",
                    (key,),
                ).fetchall()
                if keyed:
                    if (
                        len(keyed) != 1
                        or keyed[0]["kind"] != "label"
                        or keyed[0]["library_id"] != library
                        or keyed[0]["request_digest"] != digest
                    ):
                        raise RecipeError(
                            "idempotency key was already used for another library operation"
                        )
                    return self._label_operation(keyed[0])
                self._cleanup_library_data(connection)
                if connection.execute(
                    "SELECT 1 FROM library_operations WHERE kind='label' "
                    "AND library_id=? AND target_recipe_id IS NULL AND source_identity=? "
                    "AND status IN ('pending','uncertain') LIMIT 1",
                    (library, normalized_name),
                ).fetchone() is not None:
                    raise RecipeError(
                        "another creation for this normalized label name is pending or uncertain"
                    )
                if connection.execute(
                    "SELECT COUNT(*) FROM library_operations"
                ).fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status,
                    source_identity, snapshot_digest, result_metadata,
                    provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, 'label', ?, NULL, NULL, ?, ?, ?, 'pending', ?, NULL,
                    NULL, NULL, NULL, NULL, NULL, NULL, ?, ?)""", (
                    operation_id,
                    library,
                    digest,
                    _canonical(metadata),
                    key,
                    normalized_name,
                    timestamp,
                    timestamp,
                ))
                return self._label_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone(),
                    created=True,
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def begin_library_label_change(
        self,
        library_recipe_ref: Any,
        library_label_ref: Any,
        present: Any,
        *,
        expected_label_revision: Any = None,
        idempotency_key: Any,
    ) -> dict[str, Any]:
        try:
            recipe_ref = validate_library_recipe_ref(library_recipe_ref)
            label_ref = validate_library_label_ref(library_label_ref)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if (
            recipe_ref["library_id"] == "builtin"
            or label_ref["library_id"] != recipe_ref["library_id"]
        ):
            raise RecipeError(
                "external label operation requires exact refs from one external library"
            )
        if not isinstance(present, bool):
            raise RecipeError("present must be true or false")
        expected = _favorite_revision(
            expected_label_revision, "expected_label_revision"
        )
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        metadata: dict[str, Any] = {
            "action": "apply" if present else "remove",
            "library_label_ref": label_ref,
        }
        if expected is not None:
            metadata["expected_label_revision"] = expected
        digest = _hash({
            "kind": "label",
            "library_recipe_ref": recipe_ref,
            **metadata,
        })
        library = recipe_ref["library_id"]
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?",
                    (library,),
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                keyed = connection.execute(
                    "SELECT * FROM library_operations WHERE idempotency_key=?",
                    (key,),
                ).fetchall()
                if keyed:
                    if (
                        len(keyed) != 1
                        or keyed[0]["kind"] != "label"
                        or keyed[0]["library_id"] != library
                        or keyed[0]["target_recipe_id"] != recipe_ref["recipe_id"]
                        or keyed[0]["request_digest"] != digest
                    ):
                        raise RecipeError(
                            "idempotency key was already used for another library operation"
                        )
                    return self._label_operation(keyed[0])
                self._cleanup_library_data(connection)
                if connection.execute(
                    "SELECT 1 FROM library_operations WHERE kind IN "
                    "('conditional_update','archive','delete','favorite','label') "
                    "AND library_id=? AND target_recipe_id=? "
                    "AND status IN ('pending','uncertain') LIMIT 1",
                    (library, recipe_ref["recipe_id"]),
                ).fetchone() is not None:
                    raise RecipeError(
                        "another label operation for this exact external recipe is "
                        "pending or uncertain; retry its original idempotency key"
                    )
                if connection.execute(
                    "SELECT COUNT(*) FROM library_operations"
                ).fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status,
                    source_identity, snapshot_digest, result_metadata,
                    provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, 'label', ?, NULL, ?, ?, ?, ?, 'pending', ?, NULL,
                    NULL, ?, ?, NULL, NULL, NULL, ?, ?)""", (
                    operation_id,
                    library,
                    recipe_ref["recipe_id"],
                    digest,
                    _canonical(metadata),
                    key,
                    label_ref["label_id"],
                    recipe_ref["recipe_id"],
                    recipe_ref.get("version"),
                    timestamp,
                    timestamp,
                ))
                return self._label_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone(),
                    created=True,
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def begin_library_conditional_update(
        self,
        library_recipe_ref: Any,
        replacement: Any,
        current_digest: Any,
        *,
        provider_binding: Any,
        provider_principal: Any,
        idempotency_key: Any,
    ) -> dict[str, Any]:
        try:
            reference = validate_library_recipe_ref(library_recipe_ref)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if reference["library_id"] == "builtin" or "version" not in reference:
            raise RecipeError(
                "external conditional update requires an exact versioned recipe reference"
            )
        document = normalize_recipe(replacement)
        digest = _bounded_text(
            current_digest, "recipe lifecycle snapshot digest", required=True,
            maximum=64,
        )
        if re.fullmatch(r"[a-f0-9]{64}", digest or "") is None:
            raise RecipeError("recipe lifecycle snapshot digest is invalid")
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        principal = _bounded_text(
            provider_principal,
            "recipe library provider principal",
            required=True,
            maximum=300,
        )
        binding = _bounded_text(
            provider_binding,
            "recipe library provider binding",
            required=True,
            maximum=64,
        )
        if re.fullmatch(r"[a-f0-9]{64}", binding or "") is None:
            raise RecipeError("recipe library provider binding is invalid")
        metadata = {
            "action": "update",
            "provider_binding": binding,
            "provider_principal": principal,
            "replacement": document,
        }
        request_digest = _hash({
            "kind": "conditional_update",
            "library_recipe_ref": reference,
            "replacement": document,
        })
        library = reference["library_id"]
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?",
                    (library,),
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                keyed = connection.execute(
                    "SELECT * FROM library_operations WHERE idempotency_key=?", (key,)
                ).fetchall()
                if keyed:
                    if (
                        len(keyed) != 1
                        or keyed[0]["kind"] != "conditional_update"
                        or keyed[0]["library_id"] != library
                        or keyed[0]["target_recipe_id"] != reference["recipe_id"]
                        or keyed[0]["request_digest"] != request_digest
                    ):
                        raise RecipeError(
                            "idempotency key was already used for another library operation"
                        )
                    return self._lifecycle_operation(keyed[0])
                self._cleanup_library_data(connection)
                active = connection.execute(
                    "SELECT 1 FROM library_operations WHERE library_id=? "
                    "AND target_recipe_id=? AND kind IN "
                    "('conditional_update','archive','delete','favorite','label') "
                    "AND status IN ('pending','uncertain') LIMIT 1",
                    (library, reference["recipe_id"]),
                ).fetchone()
                if active is not None:
                    raise RecipeError(
                        "another mutation for this exact external recipe is pending or "
                        "uncertain; retry its original operation"
                    )
                if connection.execute(
                    "SELECT COUNT(*) FROM library_operations"
                ).fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status,
                    source_identity, snapshot_digest, result_metadata,
                    provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, 'conditional_update', ?, NULL, ?, ?, ?, ?, 'pending',
                    NULL, ?, NULL, ?, ?, NULL, NULL, NULL, ?, ?)""", (
                    operation_id, library, reference["recipe_id"], request_digest,
                    _canonical(metadata), key, digest, reference["recipe_id"],
                    reference["version"], timestamp, timestamp,
                ))
                return self._lifecycle_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone(),
                    created=True,
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def prepare_library_lifecycle(
        self,
        kind: Any,
        library_recipe_ref: Any,
        name: Any,
        snapshot_digest: Any,
        *,
        provider_binding: Any,
        provider_principal: Any,
        current_archived: Any = None,
        requested_archived: Any = None,
        recovery_of: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"archive", "delete"}:
            raise RecipeError("recipe lifecycle prepare action is invalid")
        try:
            reference = validate_library_recipe_ref(library_recipe_ref)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if reference["library_id"] == "builtin" or "version" not in reference:
            raise RecipeError(
                "external lifecycle prepare requires an exact versioned recipe reference"
            )
        recipe_name = _bounded_text(
            name, "recipe library recipe name", required=True, maximum=300
        )
        digest = _bounded_text(
            snapshot_digest, "recipe lifecycle snapshot digest", required=True,
            maximum=64,
        )
        if re.fullmatch(r"[a-f0-9]{64}", digest or "") is None:
            raise RecipeError("recipe lifecycle snapshot digest is invalid")
        principal = _bounded_text(
            provider_principal,
            "recipe library provider principal",
            required=True,
            maximum=300,
        )
        binding = _bounded_text(
            provider_binding,
            "recipe library provider binding",
            required=True,
            maximum=64,
        )
        if re.fullmatch(r"[a-f0-9]{64}", binding or "") is None:
            raise RecipeError("recipe library provider binding is invalid")
        metadata: dict[str, Any] = {
            "action": kind,
            "provider_binding": binding,
            "provider_principal": principal,
            "name": recipe_name,
        }
        if recovery_of is not None:
            if kind != "delete" or re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", recovery_of) is None:
                raise RecipeError("import recovery requires one exact original operation")
            metadata["recovery_of"] = recovery_of
        if kind == "archive":
            if not isinstance(current_archived, bool) or not isinstance(
                requested_archived, bool
            ):
                raise RecipeError(
                    "archive prepare requires current and requested archive states"
                )
            metadata.update({
                "current_archived": current_archived,
                "requested_archived": requested_archived,
            })
        elif current_archived is not None or requested_archived is not None:
            raise RecipeError("delete prepare does not accept archive state")
        request_digest = _hash({
            "kind": kind,
            "library_recipe_ref": reference,
            "snapshot_digest": digest,
            **metadata,
        })
        library = reference["library_id"]
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM library_connection_controls WHERE library_id=?",
                    (library,),
                ).fetchone() is not None:
                    raise RecipeError("recipe library connection is disabled")
                self._cleanup_library_data(connection)
                active = connection.execute(
                    "SELECT * FROM library_operations WHERE library_id=? "
                    "AND target_recipe_id=? AND kind IN "
                    "('conditional_update','archive','delete','favorite','label') "
                    "AND status IN ('pending','uncertain') ORDER BY created_at LIMIT 1",
                    (library, reference["recipe_id"]),
                ).fetchone()
                if active is not None:
                    if (
                        active["kind"] == kind
                        and active["request_digest"] == request_digest
                        and active["idempotency_key"] is None
                        and active["dispatched_at"] is None
                    ):
                        return self._lifecycle_operation(active)
                    raise RecipeError(
                        "another mutation for this exact external recipe is pending or "
                        "uncertain; finish or expire it first"
                    )
                if connection.execute(
                    "SELECT COUNT(*) FROM library_operations"
                ).fetchone()[0] >= MAX_LIBRARY_OPERATIONS:
                    raise RecipeError("recipe library operation journal is full")
                operation_id = f"libop:v1:{secrets.token_urlsafe(18)}"
                timestamp = _now()
                connection.execute("""INSERT INTO library_operations(
                    operation_id, kind, library_id, discovery_ref, target_recipe_id,
                    request_digest, request_metadata, idempotency_key, status,
                    source_identity, snapshot_digest, result_metadata,
                    provider_recipe_id, provider_version, error_code, error_text,
                    dispatched_at, created_at, updated_at
                ) VALUES(?, ?, ?, NULL, ?, ?, ?, NULL, 'pending', NULL, ?, NULL,
                    ?, ?, NULL, NULL, NULL, ?, ?)""", (
                    operation_id, kind, library, reference["recipe_id"], request_digest,
                    _canonical(metadata), digest, reference["recipe_id"],
                    reference["version"], timestamp, timestamp,
                ))
                return self._lifecycle_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone(),
                    created=True,
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def confirm_library_lifecycle(
        self, confirmation_id: Any, *, idempotency_key: Any
    ) -> dict[str, Any]:
        operation = _bounded_text(
            confirmation_id, "confirmation_id", required=True, maximum=80
        )
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe lifecycle confirmation was not found")
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None or row["kind"] not in {"archive", "delete"}:
                    raise RecipeError("recipe lifecycle confirmation was not found")
                if row["idempotency_key"] is not None:
                    if row["idempotency_key"] != key:
                        raise RecipeError(
                            "recipe lifecycle confirmation already uses another "
                            "idempotency key"
                        )
                    return self._lifecycle_operation(row)
                created_at = datetime.fromisoformat(row["created_at"])
                if (
                    created_at.tzinfo is None
                    or datetime.now(timezone.utc)
                    >= created_at + LIBRARY_LIFECYCLE_CONFIRMATION_TTL
                ):
                    timestamp = _now()
                    connection.execute(
                        "UPDATE library_operations SET status='failed', "
                        "error_code='confirmation_expired', "
                        "error_text='recipe lifecycle confirmation expired', "
                        "updated_at=? WHERE operation_id=?",
                        (timestamp, operation),
                    )
                    return self._lifecycle_operation(
                        connection.execute(
                            "SELECT * FROM library_operations WHERE operation_id=?",
                            (operation,),
                        ).fetchone()
                    )
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None or connection.execute(
                    "SELECT 1 FROM library_operations WHERE idempotency_key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used for another operation"
                    )
                timestamp = _now()
                connection.execute(
                    "UPDATE library_operations SET idempotency_key=?, updated_at=? "
                    "WHERE operation_id=? AND idempotency_key IS NULL",
                    (key, timestamp, operation),
                )
                return self._lifecycle_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                )
        except (ValueError, TypeError) as exc:
            raise RecipeError("recipe lifecycle confirmation is invalid") from exc
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def finish_library_lifecycle(
        self,
        operation_id: Any,
        status: Any,
        *,
        result: Any = None,
        error_code: Any = None,
        error: Any = None,
    ) -> dict[str, Any]:
        operation = _bounded_text(
            operation_id, "operation_id", required=True, maximum=80
        )
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe lifecycle operation was not found")
        if status not in {"confirmed", "failed", "uncertain"}:
            raise RecipeError("recipe lifecycle operation status is invalid")
        lifecycle_result = None
        if result is not None:
            if not isinstance(result, Mapping):
                raise RecipeError("recipe lifecycle result is invalid")
            try:
                reference = validate_library_recipe_ref(
                    result.get("library_recipe_ref")
                )
            except RecipeLibraryError as exc:
                raise RecipeError(str(exc)) from exc
            lifecycle_result = dict(result)
            lifecycle_result["library_recipe_ref"] = reference
        if (status == "confirmed") != (lifecycle_result is not None):
            raise RecipeError(
                "confirmed recipe lifecycle operation requires exactly one result"
            )
        code = _bounded_text(
            error_code, "recipe library error_code", maximum=80
        )
        if code is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) is None:
            raise RecipeError("recipe library error_code is invalid")
        error_text = _bounded_text(error, "recipe library error", maximum=500)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None or row["kind"] not in {
                    "conditional_update", "archive", "delete",
                }:
                    raise RecipeError("recipe lifecycle operation was not found")
                if row["status"] in {"confirmed", "failed"}:
                    return self._lifecycle_operation(row)
                if lifecycle_result is not None:
                    reference = lifecycle_result["library_recipe_ref"]
                    if (
                        reference["library_id"] != row["library_id"]
                        or reference["recipe_id"] != row["target_recipe_id"]
                        or (
                            row["kind"] in {"conditional_update", "archive"}
                            and "version" not in reference
                        )
                    ):
                        raise RecipeError(
                            "recipe lifecycle result does not match the bound target"
                        )
                    expected_keys = (
                        {"library_recipe_ref", "updated"}
                        if row["kind"] == "conditional_update"
                        else {"library_recipe_ref", "archived"}
                        if row["kind"] == "archive"
                        else {"library_recipe_ref", "deleted"}
                    )
                    expected_value = (
                        lifecycle_result.get("updated") is True
                        if row["kind"] == "conditional_update"
                        else isinstance(lifecycle_result.get("archived"), bool)
                        if row["kind"] == "archive"
                        else lifecycle_result.get("deleted") is True
                    )
                    if set(lifecycle_result) != expected_keys or not expected_value:
                        raise RecipeError("recipe lifecycle result is invalid")
                    if row["kind"] == "archive":
                        metadata = json.loads(row["request_metadata"])
                        if lifecycle_result["archived"] != metadata["requested_archived"]:
                            raise RecipeError("recipe lifecycle result is invalid")
                timestamp = _now()
                provider_version = (
                    lifecycle_result["library_recipe_ref"].get("version")
                    if lifecycle_result is not None
                    else row["provider_version"]
                )
                connection.execute("""UPDATE library_operations SET
                    status=?, result_metadata=?, error_code=?, error_text=?,
                    updated_at=? WHERE operation_id=?""", (
                    status,
                    _canonical(lifecycle_result) if lifecycle_result is not None else None,
                    code, error_text, timestamp, operation,
                ))
                if status == "confirmed" and row["kind"] == "delete":
                    connection.execute(
                        "DELETE FROM library_mappings WHERE library_id=? AND recipe_id=?",
                        (row["library_id"], row["target_recipe_id"]),
                    )
                    connection.execute(
                        "UPDATE library_operations SET error_code='recipe_deleted', "
                        "error_text='the mapped external recipe was permanently deleted', "
                        "updated_at=? WHERE kind='create' AND library_id=? "
                        "AND provider_recipe_id=? AND status='confirmed'",
                        (timestamp, row["library_id"], row["target_recipe_id"]),
                    )
                elif status == "confirmed" and provider_version is not None:
                    connection.execute(
                        "UPDATE library_mappings SET version=?, updated_at=? "
                        "WHERE library_id=? AND recipe_id=?",
                        (
                            provider_version, timestamp, row["library_id"],
                            row["target_recipe_id"],
                        ),
                    )
                self._cleanup_library_data(connection)
                return self._lifecycle_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                )
        except (json.JSONDecodeError, TypeError) as exc:
            raise RecipeError("recipe library journal is unavailable") from exc
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def disable_library_connection(self, library_id: Any) -> None:
        try:
            library = validate_library_id(library_id, allow_builtin=False)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                active = connection.execute(
                    "SELECT 1 FROM library_operations WHERE library_id=? "
                    "AND status IN ('pending','uncertain') LIMIT 1",
                    (library,),
                ).fetchone()
                if active is not None:
                    raise RecipeError(
                        "resolve pending or uncertain operations before removing this connection"
                    )
                connection.execute(
                    "INSERT INTO library_connection_controls(library_id, disabled_at) VALUES(?,?) "
                    "ON CONFLICT(library_id) DO UPDATE SET disabled_at=excluded.disabled_at",
                    (library, _now()),
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def enable_library_connection(self, library_id: Any) -> None:
        try:
            library = validate_library_id(library_id, allow_builtin=False)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM library_connection_controls WHERE library_id=?", (library,)
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def bound_library_for_discovery(self, discovery_ref: Any, *, idempotency_key: Any = None) -> str | None:
        ref = _bounded_text(discovery_ref, "discovery_ref", required=True, maximum=200)
        key = self._idempotency_key(idempotency_key)
        try:
            with self._connection() as connection:
                ref = self._discovery_ref(connection, ref)
                if key is not None:
                    snapshot = connection.execute(
                        "SELECT snapshot_key, source_identity FROM discovery_snapshots "
                        "WHERE discovery_ref=?",
                        (ref,),
                    ).fetchone()
                    if snapshot is None:
                        rows = connection.execute(
                            "SELECT DISTINCT library_id FROM library_operations "
                            "WHERE kind='create' AND idempotency_key=?",
                            (key,),
                        ).fetchall()
                    else:
                        rows = connection.execute(
                            "SELECT DISTINCT library_id FROM library_operations WHERE kind='create' "
                            "AND idempotency_key=? AND (discovery_ref=? OR "
                            "(source_identity IS ? AND snapshot_digest=?))",
                            (key, ref, snapshot["source_identity"], snapshot["snapshot_key"]),
                        ).fetchall()
                    if len(rows) > 1:
                        raise RecipeError("discovery save has multiple bound targets; exact library_id is required")
                    if rows:
                        return rows[0]["library_id"]
                rows = connection.execute(
                    "SELECT library_id FROM library_operations WHERE discovery_ref=? "
                    "AND kind='create' ORDER BY library_id",
                    (ref,),
                ).fetchall()
                if len(rows) > 1:
                    raise RecipeError("discovery save has multiple bound targets; exact library_id is required")
                return rows[0]["library_id"] if rows else None
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def library_operation_snapshot(self, operation_id: Any) -> dict[str, Any]:
        operation = _bounded_text(operation_id, "operation_id", required=True, maximum=80)
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        try:
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None:
                    raise RecipeError("recipe library operation was not found")
                result = self._operation(row)
                if row["discovery_ref"] is not None and row["status"] in ACTIVE_DISCOVERY_BINDING_STATUSES:
                    result["snapshot"] = self._resolved_snapshot(connection, row["discovery_ref"])["recipe"]
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def library_operation_for_idempotency(
        self, idempotency_key: Any
    ) -> dict[str, Any] | None:
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        try:
            with self._connection() as connection:
                if connection.execute(
                    "SELECT 1 FROM idempotency WHERE key=?", (key,)
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                rows = connection.execute(
                    "SELECT * FROM library_operations WHERE idempotency_key=?", (key,)
                ).fetchall()
                if len(rows) > 1:
                    raise RecipeError("recipe library journal is unavailable")
                return self._operation(rows[0]) if rows else None
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def claim_library_dispatch(self, operation_id: Any, *, dispatch_before: str | None = None) -> dict[str, Any]:
        operation = _bounded_text(operation_id, "operation_id", required=True, maximum=80)
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None:
                    raise RecipeError("recipe library operation was not found")
                if row["status"] != "pending" or row["dispatched_at"] is not None:
                    return self._operation(row)
                if dispatch_before is not None and datetime.now(timezone.utc) >= datetime.fromisoformat(dispatch_before):
                    connection.execute("UPDATE library_operations SET status='failed',error_code='confirmation_expired',error_text='migration confirmation expired',updated_at=? WHERE operation_id=?", (_now(), operation))
                    return self._operation(connection.execute("SELECT * FROM library_operations WHERE operation_id=?", (operation,)).fetchone())
                if row["kind"] in {"archive", "delete"}:
                    try:
                        created_at = datetime.fromisoformat(row["created_at"])
                    except (TypeError, ValueError) as exc:
                        raise RecipeError(
                            "recipe library journal is unavailable"
                        ) from exc
                    if (
                        created_at.tzinfo is None
                        or datetime.now(timezone.utc)
                        >= created_at + LIBRARY_LIFECYCLE_CONFIRMATION_TTL
                    ):
                        timestamp = _now()
                        connection.execute(
                            "UPDATE library_operations SET status='failed', "
                            "error_code='confirmation_expired', "
                            "error_text='recipe lifecycle confirmation expired', "
                            "updated_at=? WHERE operation_id=?",
                            (timestamp, operation),
                        )
                        return self._operation(
                            connection.execute(
                                "SELECT * FROM library_operations WHERE operation_id=?",
                                (operation,),
                            ).fetchone()
                        )
                timestamp = _now()
                cursor = connection.execute(
                    "UPDATE library_operations SET dispatched_at=?, error_code=NULL, "
                    "error_text=NULL, updated_at=? "
                    "WHERE operation_id=? AND status='pending' AND dispatched_at IS NULL",
                    (timestamp, timestamp, operation),
                )
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                return self._operation(row, claimed=cursor.rowcount == 1)
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def defer_library_create_for_auth(self, operation_id: Any) -> dict[str, Any]:
        """Release a dispatch claim after a definite pre-create auth rejection."""
        operation = _bounded_text(
            operation_id, "operation_id", required=True, maximum=80
        )
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None or row["kind"] != "create":
                    raise RecipeError("recipe library operation was not found")
                if row["status"] != "pending":
                    return self._library_operation(row)
                timestamp = _now()
                connection.execute(
                    "UPDATE library_operations SET dispatched_at=NULL, error_code='needs_auth', "
                    "error_text='recipe library needs_auth', updated_at=? "
                    "WHERE operation_id=? AND status='pending'",
                    (timestamp, operation),
                )
                return self._library_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def recover_library_operations(self) -> None:
        """Turn possibly dispatched provider writes from an earlier process uncertain."""
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                timestamp = _now()
                connection.execute(
                    "UPDATE library_operations SET status='uncertain', updated_at=? "
                    "WHERE status='pending' AND dispatched_at IS NOT NULL",
                    (timestamp,),
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def record_library_create_progress(self, operation_id, progress):
        if not isinstance(progress, Mapping) or set(progress) - {"slug", "library_recipe_ref", "provider_principal", "provider_binding"}:
            raise RecipeError("invalid import progress")
        slug = _bounded_text(progress.get("slug"), "import slug", maximum=300)
        reference = progress.get("library_recipe_ref")
        if reference is not None:
            reference = validate_library_recipe_ref(reference)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM library_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or row["kind"] != "create" or row["status"] not in {"pending", "uncertain"}:
                raise RecipeError("import is not awaiting recovery")
            metadata = json.loads(row["request_metadata"])
            previous = metadata.get("provider_progress", {})
            if (previous.get("slug") and slug and previous["slug"] != slug) or (reference and reference["library_id"] != row["library_id"]):
                raise RecipeError("import progress identity changed")
            if previous.get("library_recipe_ref") and previous["library_recipe_ref"]["recipe_id"] != (reference or previous["library_recipe_ref"])["recipe_id"]:
                raise RecipeError("import progress identity changed")
            for key, maximum in (("provider_principal", 300), ("provider_binding", 64)):
                value = _bounded_text(progress.get(key), key, required=True, maximum=maximum)
                if previous.get(key, value) != value:
                    raise RecipeError("import progress provider context changed")
            metadata["provider_progress"] = {**previous, **dict(progress)}
            if slug:
                metadata["provider_progress"]["slug"] = slug
            if reference:
                metadata["provider_progress"]["library_recipe_ref"] = reference
            connection.execute("UPDATE library_operations SET request_metadata=?, updated_at=? WHERE operation_id=?", (_canonical(metadata), _now(), operation_id))

    def close_removed_library_import(self, operation_id, deletion_operation_id):
        """Release only a create whose exact partial recipe was explicitly deleted."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM library_operations WHERE operation_id=?", (operation_id,)).fetchone()
            deletion = connection.execute("SELECT * FROM library_operations WHERE operation_id=?", (deletion_operation_id,)).fetchone()
            if row is None or row["kind"] != "create":
                raise RecipeError("import operation was not found")
            if row["status"] == "failed" and row["error_code"] == "incomplete_import_removed":
                return self._library_operation(row)
            progress = json.loads(row["request_metadata"]).get("provider_progress", {})
            ref = progress.get("library_recipe_ref", {})
            if row["status"] != "uncertain" or not ref or deletion is None or deletion["kind"] != "delete" or deletion["status"] != "confirmed" or deletion["library_id"] != row["library_id"] or deletion["target_recipe_id"] != ref.get("recipe_id"):
                raise RecipeError("confirmed deletion of this exact incomplete import is required")
            deletion_context = json.loads(deletion["request_metadata"])
            if any(not progress.get(key) or progress[key] != deletion_context.get(key) for key in ("provider_binding", "provider_principal")):
                raise RecipeError("import cleanup provider context changed")
            connection.execute("UPDATE library_operations SET status='failed', discovery_ref=NULL, error_code='incomplete_import_removed', error_text='Exact incomplete import removed; a new explicit save requires a new idempotency key', updated_at=? WHERE operation_id=?", (_now(), operation_id))
            return self._library_operation(connection.execute("SELECT * FROM library_operations WHERE operation_id=?", (operation_id,)).fetchone())

    def finish_library_create(
        self,
        operation_id: Any,
        status: Any,
        *,
        library_recipe_ref: Any = None,
        error_code: Any = None,
        error: Any = None,
    ) -> dict[str, Any]:
        operation = _bounded_text(operation_id, "operation_id", required=True, maximum=80)
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        if status not in {"confirmed", "failed", "uncertain"}:
            raise RecipeError("recipe library operation status is invalid")
        try:
            reference = None if library_recipe_ref is None else validate_library_recipe_ref(library_recipe_ref)
        except RecipeLibraryError as exc:
            raise RecipeError(str(exc)) from exc
        if (status == "confirmed") != (reference is not None):
            raise RecipeError("confirmed recipe library operation requires exactly one library_recipe_ref")
        code = _bounded_text(error_code, "recipe library error_code", maximum=80)
        if code is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) is None:
            raise RecipeError("recipe library error_code is invalid")
        error_text = _bounded_text(error, "recipe library error", maximum=500)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone()
                if row is None or row["kind"] != "create":
                    raise RecipeError("recipe library operation was not found")
                if row["status"] in {"confirmed", "failed"}:
                    return self._library_operation(row)
                if reference is not None and reference["library_id"] != row["library_id"]:
                    raise RecipeError("library_recipe_ref does not match the bound library")
                timestamp = _now()
                if reference is not None:
                    cursor = connection.execute("""INSERT INTO library_mappings(
                        library_id, source_identity, snapshot_digest, recipe_id, version,
                        operation_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(library_id,recipe_id) DO UPDATE SET
                        snapshot_digest=excluded.snapshot_digest, version=excluded.version,
                        operation_id=excluded.operation_id, updated_at=excluded.updated_at
                    WHERE library_mappings.library_id='builtin'
                        AND library_mappings.source_identity=excluded.source_identity""", (
                        row["library_id"], row["source_identity"], row["snapshot_digest"],
                        reference["recipe_id"], reference.get("version"), operation, timestamp, timestamp,
                    ))
                    if cursor.rowcount != 1:
                        raise RecipeError("recipe library mapping already belongs to another source")
                connection.execute("""UPDATE library_operations SET
                    status=?, result_metadata=?, provider_recipe_id=?, provider_version=?,
                    error_code=?, error_text=?, updated_at=? WHERE operation_id=?""", (
                        status, _canonical(reference) if reference is not None else None,
                        reference["recipe_id"] if reference is not None else None,
                        reference.get("version") if reference is not None else None,
                        code, error_text, timestamp, operation,
                    ))
                self._cleanup_library_data(connection)
                self._cleanup_discoveries(connection)
                return self._library_operation(connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?", (operation,)
                ).fetchone())
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def finish_library_favorite(
        self,
        operation_id: Any,
        status: Any,
        *,
        result: Any = None,
        error_code: Any = None,
        error: Any = None,
    ) -> dict[str, Any]:
        operation = _bounded_text(
            operation_id, "operation_id", required=True, maximum=80
        )
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        if status not in {"confirmed", "failed", "uncertain"}:
            raise RecipeError("recipe library operation status is invalid")
        favorite_result = None
        if result is not None:
            if not isinstance(result, Mapping):
                raise RecipeError("recipe library favorite result is invalid")
            allowed = {
                "library_id", "library_recipe_ref", "is_favorite",
                "favorite_revision", "idempotent", "reconciled",
            }
            if set(result) - allowed or not isinstance(result.get("is_favorite"), bool):
                raise RecipeError("recipe library favorite result is invalid")
            try:
                reference = validate_library_recipe_ref(
                    result.get("library_recipe_ref")
                )
            except RecipeLibraryError as exc:
                raise RecipeError(str(exc)) from exc
            favorite_result = {
                "library_id": reference["library_id"],
                "library_recipe_ref": reference,
                "is_favorite": result["is_favorite"],
            }
            if result.get("library_id") != reference["library_id"]:
                raise RecipeError("recipe library favorite result is invalid")
            if "favorite_revision" in result:
                favorite_result["favorite_revision"] = _favorite_revision(
                    result["favorite_revision"], "favorite_revision"
                )
            for name in ("idempotent", "reconciled"):
                if name in result:
                    if not isinstance(result[name], bool):
                        raise RecipeError("recipe library favorite result is invalid")
                    favorite_result[name] = result[name]
        if (status == "confirmed") != (favorite_result is not None):
            raise RecipeError(
                "confirmed recipe library favorite requires exactly one result"
            )
        code = _bounded_text(
            error_code, "recipe library error_code", maximum=80
        )
        if code is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) is None:
            raise RecipeError("recipe library error_code is invalid")
        error_text = _bounded_text(error, "recipe library error", maximum=500)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?",
                    (operation,),
                ).fetchone()
                if row is None or row["kind"] != "favorite":
                    raise RecipeError("recipe library operation was not found")
                if row["status"] in {"confirmed", "failed"}:
                    return self._favorite_operation(row)
                if favorite_result is not None:
                    reference = favorite_result["library_recipe_ref"]
                    if (
                        reference["library_id"] != row["library_id"]
                        or reference["recipe_id"] != row["target_recipe_id"]
                        or favorite_result["is_favorite"]
                        != bool(json.loads(row["request_metadata"])["is_favorite"])
                    ):
                        raise RecipeError(
                            "recipe library favorite result does not match the bound target"
                        )
                timestamp = _now()
                connection.execute("""UPDATE library_operations SET
                    status=?, result_metadata=?, provider_version=?, error_code=?,
                    error_text=?, updated_at=? WHERE operation_id=?""", (
                    status,
                    _canonical(favorite_result) if favorite_result is not None else None,
                    (
                        favorite_result["library_recipe_ref"].get("version")
                        if favorite_result is not None
                        else row["provider_version"]
                    ),
                    code, error_text, timestamp, operation,
                ))
                self._cleanup_library_data(connection)
                return self._favorite_operation(connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?",
                    (operation,),
                ).fetchone())
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def finish_library_label(
        self,
        operation_id: Any,
        status: Any,
        *,
        result: Any = None,
        error_code: Any = None,
        error: Any = None,
    ) -> dict[str, Any]:
        operation = _bounded_text(
            operation_id, "operation_id", required=True, maximum=80
        )
        if re.fullmatch(r"libop:v1:[A-Za-z0-9_-]{16,64}", operation or "") is None:
            raise RecipeError("recipe library operation was not found")
        if status not in {"confirmed", "failed", "uncertain"}:
            raise RecipeError("recipe library operation status is invalid")
        label_result = None
        if result is not None:
            if not isinstance(result, Mapping):
                raise RecipeError("recipe library label result is invalid")
            allowed = {
                "library_id",
                "library_label_ref",
                "name",
                "normalized_name",
                "library_recipe_ref",
                "present",
                "idempotent",
                "reconciled",
            }
            if set(result) - allowed:
                raise RecipeError("recipe library label result is invalid")
            try:
                label_ref = validate_library_label_ref(
                    result.get("library_label_ref")
                )
                name, normalized_name = normalize_label_name(result.get("name"))
            except RecipeLibraryError as exc:
                raise RecipeError(str(exc)) from exc
            if (
                result.get("library_id") != label_ref["library_id"]
                or result.get("normalized_name") != normalized_name
            ):
                raise RecipeError("recipe library label result is invalid")
            label_result = {
                "library_id": label_ref["library_id"],
                "library_label_ref": label_ref,
                "name": name,
                "normalized_name": normalized_name,
            }
            if "library_recipe_ref" in result:
                try:
                    label_result["library_recipe_ref"] = validate_library_recipe_ref(
                        result["library_recipe_ref"]
                    )
                except RecipeLibraryError as exc:
                    raise RecipeError(str(exc)) from exc
            if "present" in result:
                if not isinstance(result["present"], bool):
                    raise RecipeError("recipe library label result is invalid")
                label_result["present"] = result["present"]
            for name_key in ("idempotent", "reconciled"):
                if name_key in result:
                    if not isinstance(result[name_key], bool):
                        raise RecipeError("recipe library label result is invalid")
                    label_result[name_key] = result[name_key]
        if (status == "confirmed") != (label_result is not None):
            raise RecipeError(
                "confirmed recipe library label operation requires exactly one result"
            )
        code = _bounded_text(error_code, "recipe library error_code", maximum=80)
        if code is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) is None:
            raise RecipeError("recipe library error_code is invalid")
        error_text = _bounded_text(error, "recipe library error", maximum=500)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM library_operations WHERE operation_id=?",
                    (operation,),
                ).fetchone()
                if row is None or row["kind"] != "label":
                    raise RecipeError("recipe library operation was not found")
                if row["status"] in {"confirmed", "failed"}:
                    return self._label_operation(row)
                metadata = json.loads(row["request_metadata"])
                if label_result is not None:
                    label_ref = label_result["library_label_ref"]
                    if label_ref["library_id"] != row["library_id"]:
                        raise RecipeError(
                            "recipe library label result does not match the bound target"
                        )
                    if metadata["action"] == "create":
                        if (
                            label_result["normalized_name"]
                            != metadata["normalized_name"]
                            or "library_recipe_ref" in label_result
                            or "present" in label_result
                        ):
                            raise RecipeError(
                                "recipe library label result does not match the bound target"
                            )
                    else:
                        recipe_ref = label_result.get("library_recipe_ref")
                        requested_label = validate_library_label_ref(
                            metadata["library_label_ref"]
                        )
                        if (
                            recipe_ref is None
                            or recipe_ref["library_id"] != row["library_id"]
                            or recipe_ref["recipe_id"] != row["target_recipe_id"]
                            or label_ref["label_id"] != requested_label["label_id"]
                            or label_result.get("present")
                            != (metadata["action"] == "apply")
                        ):
                            raise RecipeError(
                                "recipe library label result does not match the bound target"
                            )
                timestamp = _now()
                connection.execute("""UPDATE library_operations SET
                    status=?, result_metadata=?, error_code=?, error_text=?, updated_at=?
                    WHERE operation_id=?""", (
                    status,
                    _canonical(label_result) if label_result is not None else None,
                    code,
                    error_text,
                    timestamp,
                    operation,
                ))
                self._cleanup_library_data(connection)
                return self._label_operation(
                    connection.execute(
                        "SELECT * FROM library_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                )
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def _cleanup_discoveries(self, connection: sqlite3.Connection) -> None:
        current = _now()
        failed_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=FAILED_DISCOVERY_BINDING_TTL_DAYS)
        ).isoformat()
        connection.execute(
            "DELETE FROM discovery_bindings WHERE status='failed' AND updated_at <= ?",
            (failed_cutoff,),
        )
        failed = connection.execute(
            "SELECT destination, discovery_ref FROM discovery_bindings "
            "WHERE status='failed' ORDER BY updated_at, destination, discovery_ref"
        ).fetchall()
        while len(failed) > MAX_FAILED_DISCOVERY_BINDINGS:
            row = failed.pop(0)
            connection.execute(
                "DELETE FROM discovery_bindings WHERE destination=? AND discovery_ref=?",
                (row["destination"], row["discovery_ref"]),
            )
        connection.execute("""
            DELETE FROM discovery_snapshots
            WHERE expires_at <= ? AND NOT EXISTS (
                SELECT 1 FROM discovery_bindings
                WHERE discovery_bindings.discovery_ref = discovery_snapshots.discovery_ref
                  AND discovery_bindings.status IN ('pending', 'uncertain')
            ) AND NOT EXISTS (
                SELECT 1 FROM library_operations
                WHERE library_operations.discovery_ref = discovery_snapshots.discovery_ref
                  AND library_operations.status IN ('pending', 'uncertain')
            )
        """, (current,))
        rows = connection.execute("""
            SELECT discovery_ref, document_bytes FROM discovery_snapshots
            WHERE NOT EXISTS (
                SELECT 1 FROM discovery_bindings
                WHERE discovery_bindings.discovery_ref = discovery_snapshots.discovery_ref
                  AND discovery_bindings.status IN ('pending', 'uncertain')
            ) AND NOT EXISTS (
                SELECT 1 FROM library_operations
                WHERE library_operations.discovery_ref = discovery_snapshots.discovery_ref
                  AND library_operations.status IN ('pending', 'uncertain')
            )
            ORDER BY expires_at, discovery_ref
        """).fetchall()
        total = sum(row["document_bytes"] for row in rows)
        while len(rows) > MAX_UNBOUND_DISCOVERY_SNAPSHOTS or total > MAX_UNBOUND_DISCOVERY_BYTES:
            row = rows.pop(0)
            connection.execute("DELETE FROM discovery_snapshots WHERE discovery_ref=?", (row["discovery_ref"],))
            total -= row["document_bytes"]

    def cleanup_discoveries(self) -> None:
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._cleanup_discoveries(connection)
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    @staticmethod
    def _transform_cache_key(snapshot, kind):
        return "recipe_transform:v1:" + _hash({"kind": kind, "discovery_ref": snapshot["discovery_ref"],
            "recipe_digest": snapshot["recipe_digest"], "schema_version": snapshot["recipe"]["schema_version"]})

    def cached_discovery_transform(self, discovery_ref, kind):
        """Optional exact-version memo; expired source/detail refs are never reused."""
        with self._connection() as connection:
            source = self._resolved_snapshot(connection, self._discovery_ref(connection, discovery_ref))
            key = self._transform_cache_key(source, kind)
            row = connection.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            if row is None:
                return None
            try:
                return self._resolved_snapshot(connection, row["value"])
            except RecipeError:
                return None

    def remember_discovery_transform(self, discovery_ref, result_ref, kind):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            source = self._resolved_snapshot(connection, self._discovery_ref(connection, discovery_ref))
            result = self._resolved_snapshot(connection, self._discovery_ref(connection, result_ref))
            fields = ("kind", "publisher", "url", "external_id")
            if source["source_identity"] != result["source_identity"] or any(source["recipe"]["source"].get(field) != result["recipe"]["source"].get(field) for field in fields) or recipe_source_provider(source["recipe"]) != recipe_source_provider(result["recipe"]):
                raise RecipeError("recipe transform changed source identity")
            key = self._transform_cache_key(source, kind)
            # This is disposable memo metadata, never a personal entry or binding.
            connection.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", (key, result_ref))
            # Converting back to earlier content must not leave the two snapshots pointing at each other.
            connection.execute("DELETE FROM metadata WHERE key=? AND value=?",
                               (self._transform_cache_key(result, kind), discovery_ref))
            connection.execute("DELETE FROM metadata WHERE key LIKE 'recipe_transform:v1:%' "
                               "AND value NOT IN (SELECT discovery_ref FROM discovery_snapshots)")
            connection.execute("DELETE FROM metadata WHERE key IN (SELECT key FROM metadata "
                               "WHERE key LIKE 'recipe_transform:v1:%' ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                               (MAX_UNBOUND_DISCOVERY_SNAPSHOTS,))

    def persist_discovery(
        self, value: Any, *, source_identity: str | None = None,
        trusted_store_product_hints: bool = False,
    ) -> dict[str, Any]:
        """Store a trusted source projection; import identity is service-derived."""
        if source_identity is not None and re.fullmatch(r"(?:import|adapt):v1:[a-f0-9]{64}", source_identity) is None:
            raise RecipeError("qualified discovery identity is invalid")
        document, snapshot_key, content_hash, attribution_digest = self._snapshot_parts(
            value, source_identity,
            trusted_store_product_hints=trusted_store_product_hints,
        )
        serialized = _canonical(document)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._cleanup_discoveries(connection)
                row = connection.execute(
                    "SELECT discovery_ref FROM discovery_snapshots WHERE snapshot_key=?", (snapshot_key,)
                ).fetchone()
                current = datetime.now(timezone.utc)
                if row is None:
                    binding = connection.execute(
                        "SELECT discovery_ref, recipe_id, recipe_revision FROM discovery_bindings "
                        "WHERE destination='builtin' AND status='confirmed' AND snapshot_key=?",
                        (snapshot_key,),
                    ).fetchone()
                    if binding is None:
                        namespace = connection.execute(
                            "SELECT value FROM metadata WHERE key='discovery_namespace'"
                        ).fetchone()[0]
                        ref = f"discovery:v1:{namespace}:{secrets.token_urlsafe(18)}"
                    else:
                        ref = binding["discovery_ref"]
                        revision = connection.execute(
                            "SELECT document FROM revisions WHERE recipe_id=? AND revision=?",
                            (binding["recipe_id"], binding["recipe_revision"]),
                        ).fetchone()
                        if revision is None:
                            raise RecipeError("recipe bank is unavailable")
                        document, bound_key, content_hash, attribution_digest = (
                            self._snapshot_parts(
                                _stored_recipe_document(revision["document"]), source_identity,
                                trusted_store_product_hints=True,
                            )
                        )
                        if bound_key != snapshot_key:
                            raise RecipeError("recipe bank is unavailable")
                        serialized = _canonical(document)
                    created = current.isoformat()
                    connection.execute("""
                        INSERT INTO discovery_snapshots(
                            discovery_ref, snapshot_key, document, source_identity, content_hash, attribution_digest,
                            created_at, renewed_at, expires_at, document_bytes
                        ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    """, (ref, snapshot_key, serialized, source_identity or source_key(document), content_hash, attribution_digest,
                          created, created, self._expiry(current), len(serialized.encode("utf-8"))))
                else:
                    ref = row["discovery_ref"]
                    connection.execute(
                        "UPDATE discovery_snapshots SET renewed_at=?, expires_at=? WHERE discovery_ref=?",
                        (current.isoformat(), self._expiry(current), ref),
                    )
                self._cleanup_discoveries(connection)
                return self._resolved_snapshot(connection, ref)
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def resolve_discovery(
        self,
        value: Any,
        *,
        destination: Any = None,
        binding_status: Any = None,
        _transaction=None,
    ) -> dict[str, Any]:
        if (destination is None) != (binding_status is None):
            raise RecipeError("destination and binding_status must be supplied together")
        resolved_destination = None if destination is None else self._destination(destination)
        if resolved_destination == "builtin":
            raise RecipeError("built-in discovery bindings are created only by save")
        if binding_status is not None and (
            not isinstance(binding_status, str)
            or binding_status not in ACTIVE_DISCOVERY_BINDING_STATUSES
        ):
            raise RecipeError("discovery binding status must be pending or uncertain")
        try:
            with (nullcontext(_transaction) if _transaction is not None else self._connection()) as connection:
                if _transaction is None:
                    connection.execute(
                        "BEGIN IMMEDIATE" if resolved_destination is not None else "BEGIN"
                    )
                ref = self._discovery_ref(connection, value)
                resolved = self._resolved_snapshot(connection, ref)
                if resolved_destination is not None:
                    existing = connection.execute(
                        "SELECT status FROM discovery_bindings WHERE destination=? AND discovery_ref=?",
                        (resolved_destination, ref),
                    ).fetchone()
                    if existing is not None and existing["status"] not in ACTIVE_DISCOVERY_BINDING_STATUSES:
                        raise RecipeError("discovery binding is already terminal")
                    timestamp = _now()
                    connection.execute("""
                        INSERT INTO discovery_bindings(
                            destination, discovery_ref, snapshot_key, status,
                            recipe_id, recipe_revision,
                            created_at, updated_at
                        ) VALUES(?,?,?, ?,NULL,NULL,?,?)
                        ON CONFLICT(destination, discovery_ref) DO UPDATE SET
                            snapshot_key=excluded.snapshot_key,
                            status=excluded.status, updated_at=excluded.updated_at
                    """, (
                        resolved_destination, ref,
                        connection.execute(
                            "SELECT snapshot_key FROM discovery_snapshots WHERE discovery_ref=?", (ref,)
                        ).fetchone()[0],
                        binding_status, timestamp, timestamp,
                    ))
                    resolved["binding"] = {
                        "destination": resolved_destination,
                        "status": binding_status,
                    }
                return resolved
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def _bound_builtin_recipe(
        self, connection: sqlite3.Connection, binding: sqlite3.Row
    ) -> dict[str, Any]:
        current = connection.execute(
            "SELECT * FROM recipes WHERE id=?", (binding["recipe_id"],)
        ).fetchone()
        revision = connection.execute(
            "SELECT status, document, created_at FROM revisions WHERE recipe_id=? AND revision=?",
            (binding["recipe_id"], binding["recipe_revision"]),
        ).fetchone()
        if current is None or revision is None:
            raise RecipeError("recipe bank is unavailable")
        result = _stored_recipe_document(revision["document"])
        result.update({
            "id": current["id"],
            "revision": binding["recipe_revision"],
            "status": revision["status"],
            "created_at": current["created_at"],
            "updated_at": revision["created_at"],
            "created_via": current["created_via"],
            "content_fingerprint": content_fingerprint(result),
            "recipe_key": f"bank:{current['id']}",
            "library_recipe_ref": {
                "library_id": "builtin",
                "recipe_id": current["id"],
                "version": str(binding["recipe_revision"]),
            },
            "created": False,
            "idempotent": True,
        })
        favorite = self._favorite_state(connection, current["id"])
        result.update({key: favorite[key] for key in ("library_id", "is_favorite", "favorite_revision")})
        result.update(self._entry_metadata(connection, current["id"]))
        return result

    def save_discovery(self, value: Any, *, status: str = "active", idempotency_key: Any = None, _transaction=None) -> dict[str, Any]:
        if not isinstance(status, str) or status not in {"active", "draft"}:
            raise RecipeError("recipe status must be active or draft")
        ref = _bounded_text(value, "discovery_ref", required=True, maximum=200)
        key = self._idempotency_key(idempotency_key)
        try:
            with (nullcontext(_transaction) if _transaction is not None else self._connection()) as connection:
                if _transaction is None:
                    connection.execute("BEGIN IMMEDIATE")
                ref = self._discovery_ref(connection, ref)
                request_hash = _hash({"discovery_ref": ref, "status": status})
                if existing := self._idem(connection, key, "save_discovery", request_hash):
                    return existing
                bound = connection.execute(
                    "SELECT * FROM discovery_bindings WHERE destination='builtin' AND discovery_ref=?",
                    (ref,),
                ).fetchone()
                if bound is not None:
                    if bound["status"] != "confirmed":
                        raise RecipeError("built-in discovery binding is invalid")
                    result = self._bound_builtin_recipe(connection, bound)
                    self._store_idem(connection, key, "save_discovery", request_hash, result)
                    return result
                resolved = self._resolved_snapshot(connection, ref)
                recipe = resolved["recipe"]
                source_identity = resolved["source_identity"]
                qualified = source_identity if str(source_identity).startswith(("import:v1:", "adapt:v1:")) else None
                existing = (connection.execute("SELECT * FROM recipes WHERE source_key=?", (qualified,)).fetchone()
                            if qualified else self._source_duplicate(connection, recipe))
                if str(source_identity).startswith("import:v1:") and existing is None:
                    legacy = self._source_duplicate(connection, recipe)
                    if legacy is not None:
                        return {**self._record(connection, legacy, created=False), "conflict": {
                            "kind": "legacy_source_identity", "discovery_ref": ref,
                            "requires": "reconcile the original source account before copying"}}
                if existing is not None:
                    _, _, existing_content_hash, existing_attribution_digest = self._snapshot_parts(
                        _stored_recipe_document(existing["document"]), qualified,
                        trusted_store_product_hints=True,
                    )
                    if (
                        existing_content_hash != resolved["content_hash"]
                        or existing_attribution_digest != resolved["attribution_digest"]
                    ):
                        result = self._record(connection, existing, created=False)
                        result["conflict"] = {
                            "kind": "source_changed",
                            "discovery_ref": ref,
                            "existing_recipe_ref": {
                                "id": existing["id"],
                                "revision": existing["revision"],
                            },
                            "requires": "explicit update with discovery_ref and expected_revision",
                        }
                        self._store_idem(connection, key, "save_discovery", request_hash, result)
                        return result
                result = self._record(connection, existing, created=False) if existing is not None else self._save(connection, recipe, status, None, "discovery", migration_identity=qualified)
                timestamp = _now()
                connection.execute("""
                    INSERT INTO discovery_bindings(
                        destination, discovery_ref, snapshot_key, status,
                        recipe_id, recipe_revision,
                        created_at, updated_at
                    ) VALUES('builtin',?,?,'confirmed',?,?,?,?)
                """, (
                    ref,
                    connection.execute(
                        "SELECT snapshot_key FROM discovery_snapshots WHERE discovery_ref=?", (ref,)
                    ).fetchone()[0],
                    result["id"], result["revision"], timestamp, timestamp,
                ))
                self._store_idem(connection, key, "save_discovery", request_hash, result)
                self._cleanup_discoveries(connection)
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    @staticmethod
    def _source_duplicate(connection, recipe):
        """Reconcile pre-case-preserving lookup keys from exact stored evidence.

        Runs only within an existing explicit bank-write transaction. Recipe
        documents, revisions, frozen references and usage keys are unchanged.
        """
        identity = source_key(recipe)
        if identity is None:
            return None
        source = recipe.get("source") or {}
        legacy = (f"{_normalized_text(source['publisher'])}:{_normalized_text(source['external_id'])}"
                  if source.get("publisher") and source.get("external_id") else identity)
        rows = connection.execute("SELECT * FROM recipes WHERE source_key IN (?,?)", (identity, legacy)).fetchall()
        match = None
        for row in rows:
            if str(row["source_key"]).startswith(("import:v1:", "adapt:v1:", "migration:")):
                continue  # Qualified internal identities are not attribution keys.
            stored_identity = source_key(_stored_recipe_document(row["document"]))
            if stored_identity != row["source_key"]:
                # An uppercase legacy ID may occupy the lowercase ID's key.
                connection.execute("UPDATE recipes SET source_key=? WHERE id=?", (stored_identity, row["id"]))
            if stored_identity == identity:
                match = row
        return match

    def source_entry(self, source_identity: str) -> dict[str, Any] | None:
        """Internal exact source lookup for a confirmed import/migration context."""
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM recipes WHERE source_key=?", (source_identity,)).fetchone()
            return self._record(connection, row, created=False) if row is not None else None

    def restore_private_entry(self, group: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one fully verified private archive group under offline ownership.

        The codec verifies the complete closed archive and installs its assets
        first. This is deliberately separate from ordinary recipe save/input.
        """
        entry, revisions = group["entry"], group["revisions"]
        recipe_id = entry["id"]
        recipe = revisions[-1]["document"]
        pack, favorite = entry["pack"], entry["favorite"]
        metadata = (entry["entry_origin"], *(pack[key] for key in ("pack_id", "recipe_id", "version", "baseline_hash"))) if pack else (entry["entry_origin"], None, None, None, None)
        desired_history = [(row["revision"], row["status"], _canonical(row["document"]), row["created_at"]) for row in revisions]
        desired_favorite = [("builtin", int(favorite["is_favorite"]), favorite["favorite_revision"], favorite["created_at"], favorite["updated_at"])] if favorite else []
        provenance = pack.get("status_provenance") if pack else None
        desired_provenance = (provenance["applied_revision"], int(provenance["local_status"])) if provenance else None
        def result(outcome, reason=None):
            return {"outcome": outcome, "recipe_id": recipe_id, **({"reason": reason} if reason else {})}
        try:
            with self._connection(restore=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                if pack and connection.execute("SELECT 1 FROM pack_deletions WHERE pack_id=? AND pack_recipe_id=?",
                                               (pack["pack_id"], pack["recipe_id"])).fetchone():
                    return result("conflict", "previously_deleted_collection_entry")
                current = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
                history = connection.execute("SELECT revision,status,document,created_at FROM revisions WHERE recipe_id=? ORDER BY revision", (recipe_id,)).fetchall()
                origin = connection.execute("SELECT entry_origin,pack_id,pack_recipe_id,pack_version,baseline_hash FROM recipe_entry_metadata WHERE recipe_id=?", (recipe_id,)).fetchone()
                favorites = connection.execute("SELECT library_id,is_favorite,favorite_revision,created_at,updated_at FROM recipe_favorites WHERE recipe_id=?", (recipe_id,)).fetchall()
                status_provenance = connection.execute(
                    "SELECT applied_revision,local_status FROM recipe_pack_status WHERE recipe_id=?", (recipe_id,)).fetchone()
                if current is not None:
                    fields = ("revision", "status", "source_key", "created_at", "updated_at", "created_via")
                    equal = (all(current[key] == entry[key] for key in fields)
                             and _stored_recipe_document(current["document"]) == recipe
                             and [tuple(row) for row in history] == desired_history
                             and origin is not None and tuple(origin) == metadata
                             and [tuple(row) for row in favorites] == desired_favorite
                             and (tuple(status_provenance) if status_provenance else None) == desired_provenance)
                    return result("unchanged") if equal else result("conflict", "local_entry_differs")
                if history or origin is not None or favorites or status_provenance:
                    return result("conflict", "local_identity_rows_exist")
                if entry["source_key"] is not None and connection.execute("SELECT 1 FROM recipes WHERE source_key=?", (entry["source_key"],)).fetchone():
                    return result("conflict", "source_identity_exists")
                if entry["source_key"] is not None and (
                    connection.execute("SELECT 1 FROM library_operations WHERE library_id='builtin' AND source_identity=?", (entry["source_key"],)).fetchone()
                    or connection.execute("SELECT 1 FROM migration_mappings WHERE destination_library='builtin' AND source_id=?", (entry["source_key"],)).fetchone()
                ):
                    return result("conflict", "local_history_references_source_identity")
                if pack and connection.execute("SELECT 1 FROM recipe_entry_metadata WHERE pack_id=? AND pack_recipe_id=?", (pack["pack_id"], pack["recipe_id"])).fetchone():
                    return result("conflict", "pack_identity_exists")
                for query in (
                    "SELECT 1 FROM discovery_bindings WHERE destination='builtin' AND recipe_id=?",
                    "SELECT 1 FROM library_mappings WHERE library_id='builtin' AND recipe_id=?",
                    "SELECT 1 FROM library_operations WHERE library_id='builtin' AND (target_recipe_id=?1 OR provider_recipe_id=?1)",
                    "SELECT 1 FROM migration_mappings WHERE source_library='builtin' AND source_id=?",
                ):
                    if connection.execute(query, (recipe_id,)).fetchone():
                        return result("conflict", "local_history_references_identity")
                def references(value):
                    if isinstance(value, dict):
                        return (value.get("id") == recipe_id or value.get("recipe_id") == recipe_id
                                or any(references(item) for item in value.values()))
                    return isinstance(value, list) and any(references(item) for item in value)
                for table, column in (("idempotency", "response_json"), ("migration_mappings", "destination_ref"),
                                      ("migration_items", "frozen"), ("migration_items", "progress")):
                    for row in connection.execute(f"SELECT {column} FROM {table}"):
                        if row[0] and references(json.loads(row[0])):
                            return result("conflict", "local_history_references_identity")
                connection.execute("INSERT INTO recipes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                    recipe_id, entry["revision"], entry["status"], recipe["name"], self._search_text(recipe),
                    entry["source_key"], content_fingerprint(recipe), _hash(recipe), _canonical(recipe),
                    entry["created_at"], entry["updated_at"], entry["created_via"]))
                connection.executemany("INSERT INTO revisions VALUES(?,?,?,?,?)", [(recipe_id, *row) for row in desired_history])
                connection.execute("INSERT INTO recipe_entry_metadata VALUES(?,?,?,?,?,?)", (recipe_id, *metadata))
                if desired_provenance:
                    connection.execute("INSERT INTO recipe_pack_status VALUES(?,?,?)", (recipe_id, *desired_provenance))
                if favorite:
                    connection.execute("INSERT INTO recipe_favorites VALUES(?,?,?,?,?,?)", ("builtin", recipe_id, *desired_favorite[0][1:]))
                return result("created")
        except sqlite3.Error as exc:
            raise RecipeError("private recipe entry could not be restored") from exc

    def _save(self, connection: sqlite3.Connection, recipe: Mapping[str, Any], status: str, key: str | None, created_via: str, *, migration_identity: str | None = None) -> dict[str, Any]:
        request_hash = _hash({"recipe": recipe, "status": status})
        if existing := self._idem(connection, key, "save", request_hash):
            return existing
        content_hash = _hash(recipe)
        source_identity = migration_identity or source_key(recipe)
        if source_identity:
            duplicate = (connection.execute("SELECT * FROM recipes WHERE source_key=?", (source_identity,)).fetchone()
                         if migration_identity else self._source_duplicate(connection, recipe))
            if duplicate is not None:
                if duplicate["content_hash"] != content_hash:
                    raise RecipeError("source identity already belongs to a different recipe revision")
                result = self._record(connection, duplicate, created=False)
                result["duplicate"] = "source_key"
                self._store_idem(connection, key, "save", request_hash, result)
                return result
        validate_recipe_image(recipe, self.assets)
        fingerprint = content_fingerprint(recipe)
        warning = connection.execute("SELECT id FROM recipes WHERE content_fingerprint=? LIMIT 1", (fingerprint,)).fetchone()
        created_at = _now()
        recipe_id = f"rec_{secrets.token_hex(12)}"
        connection.execute(
            "INSERT INTO recipes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (recipe_id, 1, status, recipe["name"], self._search_text(recipe), source_identity, fingerprint, content_hash, _canonical(recipe), created_at, created_at, created_via),
        )
        connection.execute("INSERT INTO revisions VALUES(?,?,?,?,?)", (recipe_id, 1, status, _canonical(recipe), created_at))
        connection.execute("INSERT INTO recipe_entry_metadata(recipe_id, entry_origin) VALUES(?, 'user')", (recipe_id,))
        row = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
        result = self._record(connection, row, created=True)
        if warning:
            result["duplicate_warning"] = {"kind": "content_fingerprint", "recipe_id": warning["id"]}
        self._store_idem(connection, key, "save", request_hash, result)
        return result

    def prepare_input(self, value: Any, *, prior: Mapping[str, Any] | None = None, _transaction=None) -> dict[str, Any]:
        """Resolve caller-carried local references before dropping server fields."""
        if not isinstance(value, Mapping):
            raise RecipeError("recipe must be an object")
        originals = []
        if prior is not None:
            originals.append(_normalize_stored_revision(prior))
        reference = value.get("recipe_ref")
        if isinstance(reference, Mapping):
            if set(reference) != {"id", "revision"}:
                raise RecipeError("copied recipe_ref must contain an exact id and revision")
            originals.append(_normalize_stored_revision(
                self.get(reference["id"], reference["revision"], _transaction=_transaction),
            ))
        if value.get("id") is not None:
            if value.get("revision") is None:
                raise RecipeError("copied recipe id requires its exact revision")
            originals.append(_normalize_stored_revision(
                self.get(value["id"], value["revision"], _transaction=_transaction),
            ))
        if value.get("library_recipe_ref") is not None:
            ref = validate_library_recipe_ref(value["library_recipe_ref"])
            if ref["library_id"] != "builtin":
                raise RecipeError("external recipe copies require an exact service-resolved discovery")
            if "version" not in ref:
                raise RecipeError("a copied recipe reference requires its exact version")
            originals.append(_normalize_stored_revision(
                self.get(ref["recipe_id"], ref["version"], _transaction=_transaction),
            ))
        if value.get("discovery_ref") is not None:
            originals.append(self.resolve_discovery(value["discovery_ref"], _transaction=_transaction)["recipe"])
        if originals and any(_canonical(item) != _canonical(originals[0]) for item in originals[1:]):
            raise RecipeError("copied recipe references disagree")
        prepared = prepare_recipe_input(value, prior=originals[0] if originals else None)
        if prior is None:
            for evidence in recipe_evidence_fields(prepared).values():
                if evidence.get("acceptance") is not None or evidence.get("calculation") is not None or evidence.get("project_review") is not None:
                    raise RecipeError("estimate acceptance, project review and calculation are service-owned; save the exact discovery instead")
        return prepared

    def save(self, value: Any, *, status: str = "active", idempotency_key: Any = None) -> dict[str, Any]:
        if not isinstance(status, str) or status not in {"active", "draft"}:
            raise RecipeError("recipe status must be active or draft")
        recipe = normalize_recipe(value)
        key = self._idempotency_key(idempotency_key)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self._save(connection, recipe, status, key, "hermes")
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def import_pack_record(
        self, recipe: Any, *, pack_id: str, recipe_id: str, version: str,
        status: str = "ready", entry_origin: str = "bundled", archive_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Import one record from a caller-verified pack, never from ordinary RPC.

        The caller establishes archive provenance and installs exact managed
        assets. Each record commits independently so interrupted packs resume.
        An existing matching entry keeps its history, favorite and archive state.
        """
        pack_id = _bounded_text(pack_id, "pack_id", required=True, maximum=128)
        pack_recipe_id = _bounded_text(recipe_id, "pack recipe_id", required=True, maximum=256)
        version = _bounded_text(version, "pack version", required=True, maximum=128)
        if archive_sha256 is not None and (not isinstance(archive_sha256, str)
                or re.fullmatch(r'[0-9a-f]{64}', archive_sha256) is None):
            raise RecipeError("pack archive SHA-256 is invalid")
        if entry_origin not in {"bundled", "collection"}:
            raise RecipeError("pack entry_origin must be bundled or collection")
        if status not in ("ready", "draft"):
            raise RecipeError("pack record status must be ready or draft")
        recipe = normalize_recipe(recipe)
        if recipe_source_provider(recipe) is not None:
            raise RecipeError("store-bound recipes cannot be imported from a bundled pack")
        content_hash = _hash(recipe)
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                deleted = connection.execute("SELECT source_digest,deletion_id FROM pack_deletions WHERE pack_id=? AND pack_recipe_id=?",
                                             (pack_id, pack_recipe_id)).fetchone()
                if deleted:
                    return {"outcome": "kept_deleted", "deletion_id": deleted["deletion_id"],
                            "source_matches": _hash(source_key(recipe)) == deleted["source_digest"]}
                existing = connection.execute(
                    "SELECT r.*, m.baseline_hash, m.entry_origin AS pack_entry_origin "
                    "FROM recipe_entry_metadata m JOIN recipes r ON r.id=m.recipe_id "
                    "WHERE m.pack_id=? AND m.pack_recipe_id=?",
                    (pack_id, pack_recipe_id),
                ).fetchone()
                if existing is not None:
                    if existing["pack_entry_origin"] != entry_origin:
                        raise RecipeError("pack identity belongs to a different origin")
                    result = self._record(connection, existing, created=False)
                    search_text = self._search_text(_stored_recipe_document(existing["document"]))
                    if existing["search_text"] != search_text:
                        connection.execute(
                            "UPDATE recipes SET search_text=? WHERE id=?",
                            (search_text, existing["id"]),
                        )
                    if existing["content_hash"] != existing["baseline_hash"]:
                        decision = connection.execute("SELECT value FROM metadata WHERE key=?",
                                                      ('pack-resolution:' + existing['id'],)).fetchone()
                        expected_decision = self._pack_keep_decision(existing, pack_id, pack_recipe_id,
                                                                     version, content_hash, archive_sha256)
                        if archive_sha256 and decision and decision[0] == _canonical(expected_decision):
                            connection.execute("UPDATE recipe_entry_metadata SET pack_version=? WHERE recipe_id=?",
                                               (version, existing['id']))
                            result = self._record(connection, existing, created=False)
                            return {"outcome": "unchanged", "resolution": "keep_local", "recipe": result}
                        return {"outcome": "conflict", "reason": "locally_modified", "recipe": result}
                    local_status = self._pack_status_is_local(connection, existing['id'])
                    def remember_status(revision):
                        connection.execute(
                            "INSERT OR REPLACE INTO recipe_pack_status VALUES(?,?,?)",
                            (existing["id"], revision, int(local_status)))
                    if content_hash == existing["baseline_hash"]:
                        next_status = (existing["status"] if local_status or existing["status"] == "archived"
                                       else "active" if status == "ready" else "draft")
                        if existing["status"] != next_status:
                            revision, updated_at = existing["revision"] + 1, _now()
                            connection.execute(
                                "UPDATE recipes SET revision=?,status=?,updated_at=? WHERE id=?",
                                (revision, next_status, updated_at, existing["id"]),
                            )
                            connection.execute(
                                "INSERT INTO revisions VALUES(?,?,?,?,?)",
                                (existing["id"], revision, next_status, existing["document"], updated_at),
                            )
                        connection.execute("UPDATE recipe_entry_metadata SET pack_version=? WHERE recipe_id=?", (version, existing["id"]))
                        result = self._record(connection, connection.execute("SELECT * FROM recipes WHERE id=?", (existing["id"],)).fetchone(), created=False)
                        remember_status(result["revision"])
                        return {"outcome": "updated" if existing["status"] != next_status else "unchanged", "recipe": result}
                    next_status = existing["status"] if local_status or existing["status"] == "archived" else ("active" if status == "ready" else "draft")
                    validate_recipe_image(recipe, self.assets, prior=_stored_recipe_document(existing["document"]))
                    duplicate = self._source_duplicate(connection, recipe)
                    if duplicate is not None and duplicate["id"] != existing["id"]:
                        return {"outcome": "conflict", "reason": "source_identity_exists", "recipe": result}
                    revision, updated_at = existing["revision"] + 1, _now()
                    connection.execute(
                        "UPDATE recipes SET revision=?,status=?,name=?,search_text=?,source_key=?,content_fingerprint=?,content_hash=?,document=?,updated_at=? WHERE id=?",
                        (revision, next_status, recipe["name"], self._search_text(recipe), source_key(recipe), content_fingerprint(recipe), content_hash, _canonical(recipe), updated_at, existing["id"]))
                    connection.execute("INSERT INTO revisions VALUES(?,?,?,?,?)", (existing["id"], revision, next_status, _canonical(recipe), updated_at))
                    connection.execute("UPDATE recipe_entry_metadata SET pack_version=?,baseline_hash=? WHERE recipe_id=?", (version, content_hash, existing["id"]))
                    remember_status(revision)
                    result = self._record(connection, connection.execute("SELECT * FROM recipes WHERE id=?", (existing["id"],)).fetchone(), created=False)
                    return {"outcome": "updated", "recipe": result}
                identity = source_key(recipe)
                duplicate = self._source_duplicate(connection, recipe)
                if duplicate is not None:
                    return {"outcome": "conflict", "reason": "source_identity_exists", "recipe": self._record(connection, duplicate, created=False)}
                result = self._save(connection, recipe, "active" if status == "ready" else "draft", None, "pack")
                connection.execute(
                    "UPDATE recipe_entry_metadata SET entry_origin=?, pack_id=?, pack_recipe_id=?, pack_version=?, baseline_hash=? WHERE recipe_id=?",
                    (entry_origin, pack_id, pack_recipe_id, version, content_hash, result["id"]),
                )
                connection.execute("INSERT INTO recipe_pack_status VALUES(?,?,0)", (result["id"], result["revision"]))
                result.update(self._entry_metadata(connection, result["id"]))
                return {"outcome": "created", "recipe": result}
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    @staticmethod
    def _pack_status_is_local(connection, recipe_id):
        provenance = connection.execute('SELECT applied_revision,local_status FROM recipe_pack_status WHERE recipe_id=?',
                                        (recipe_id,)).fetchone()
        since = provenance['applied_revision'] if provenance else 0
        history = list(connection.execute('SELECT revision,status,document FROM revisions WHERE recipe_id=? AND revision>=? ORDER BY revision',
                                          (recipe_id, since)))
        # Legacy status-only history remains conservatively local. With known
        # importer provenance, every later status transition is household intent.
        return bool(provenance and provenance['local_status']) or any(
            old['status'] != new['status'] and (provenance is not None or old['document'] == new['document'])
            for old, new in zip(history, history[1:]))

    @staticmethod
    def _pack_keep_decision(existing, pack_id, pack_recipe_id, version, publisher_hash, archive_sha256):
        return {'format': 1, 'disposition': 'keep_local', 'pack_id': pack_id, 'pack_recipe_id': pack_recipe_id,
                'pack_version': version, 'archive_sha256': archive_sha256, 'publisher_hash': publisher_hash,
                'local_hash': existing['content_hash'], 'expected_revision': existing['revision']}

    def resolve_pack_record_conflict(self, recipe, *, pack_id, recipe_id, version, archive_sha256,
                                     expected_revision, disposition, status='ready', entry_origin='bundled'):
        """Resolve one verified pack record under the installer's offline ownership.

        Keep-local is a decision for these exact local bytes/revision and this
        exact archive, not permission to ignore later publisher or local edits.
        It is maintenance workflow metadata, omitted from private recipe export.
        """
        if disposition not in {'keep_local', 'adopt_publisher'}:
            raise RecipeError('resolution must be keep_local or adopt_publisher')
        if type(expected_revision) is not int or expected_revision < 1:
            raise RecipeError('resolution requires the exact expected recipe revision')
        if not isinstance(archive_sha256, str) or re.fullmatch(r'[0-9a-f]{64}', archive_sha256) is None:
            raise RecipeError('resolution requires the exact verified archive SHA-256')
        pack_id = _bounded_text(pack_id, 'pack_id', required=True, maximum=128)
        recipe_id = _bounded_text(recipe_id, 'pack recipe_id', required=True, maximum=256)
        version = _bounded_text(version, 'pack version', required=True, maximum=128)
        if entry_origin not in {'bundled', 'collection'} or status not in {'ready', 'draft'}:
            raise RecipeError('resolution pack origin/status is invalid')
        recipe = normalize_recipe(recipe)
        if recipe_source_provider(recipe) is not None:
            raise RecipeError('store-bound recipes cannot resolve a pack conflict')
        publisher_hash = _hash(recipe)
        try:
            with self._connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                existing = connection.execute('''SELECT r.*,m.baseline_hash,m.entry_origin
                    FROM recipes r JOIN recipe_entry_metadata m ON m.recipe_id=r.id
                    WHERE m.pack_id=? AND m.pack_recipe_id=?''', (pack_id, recipe_id)).fetchone()
                if existing is None or existing['entry_origin'] != entry_origin:
                    raise RecipeError('the selected recipe does not belong to this exact pack')
                if existing['revision'] != expected_revision:
                    raise RecipeError('recipe changed after review; inspect its new revision before resolving')
                if existing['content_hash'] == existing['baseline_hash']:
                    raise RecipeError('selected pack recipe has no local content conflict')
                key = 'pack-resolution:' + existing['id']
                if disposition == 'keep_local':
                    decision = self._pack_keep_decision(existing, pack_id, recipe_id, version,
                                                        publisher_hash, archive_sha256)
                    connection.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)', (key, _canonical(decision)))
                else:
                    validate_recipe_image(recipe, self.assets, prior=_stored_recipe_document(existing['document']))
                    duplicate = self._source_duplicate(connection, recipe)
                    if duplicate is not None and duplicate['id'] != existing['id']:
                        raise RecipeError('publisher source identity belongs to another recipe')
                    local_status = self._pack_status_is_local(connection, existing['id'])
                    next_status = (existing['status'] if local_status or existing['status'] == 'archived'
                                   else 'active' if status == 'ready' else 'draft')
                    revision, updated_at = existing['revision'] + 1, _now()
                    connection.execute('''UPDATE recipes SET revision=?,status=?,name=?,search_text=?,source_key=?,
                        content_fingerprint=?,content_hash=?,document=?,updated_at=? WHERE id=?''',
                        (revision, next_status, recipe['name'], self._search_text(recipe), source_key(recipe), content_fingerprint(recipe),
                         publisher_hash, _canonical(recipe), updated_at, existing['id']))
                    connection.execute('INSERT INTO revisions VALUES(?,?,?,?,?)',
                                       (existing['id'], revision, next_status, _canonical(recipe), updated_at))
                    connection.execute('UPDATE recipe_entry_metadata SET baseline_hash=? WHERE recipe_id=?',
                                       (publisher_hash, existing['id']))
                    connection.execute('INSERT OR REPLACE INTO recipe_pack_status VALUES(?,?,?)', (existing['id'], revision, int(local_status)))
                    connection.execute('DELETE FROM metadata WHERE key=?', (key,))
                connection.execute('UPDATE recipe_entry_metadata SET pack_version=? WHERE recipe_id=?',
                                   (version, existing['id']))
                current = connection.execute('SELECT revision,status FROM recipes WHERE id=?', (existing['id'],)).fetchone()
                return {'resolved': True, 'disposition': disposition, 'pack_id': pack_id,
                        'pack_recipe_id': recipe_id, 'bank_recipe_id': existing['id'],
                        'revision': current['revision'], 'status': current['status'], 'archive_sha256': archive_sha256}
        except sqlite3.Error as exc:
            raise RecipeError('recipe conflict resolution could not be committed') from exc

    def get(self, recipe_id: Any, revision: Any = None, *, _transaction=None) -> dict[str, Any]:
        recipe_id = _bounded_text(recipe_id, "recipe_id", required=True, maximum=80)
        if isinstance(revision, str) and re.fullmatch(r"[1-9][0-9]*", revision):
            revision = int(revision)
        try:
            with (nullcontext(_transaction) if _transaction is not None else self._connection()) as connection:
                if _transaction is None:
                    connection.execute("BEGIN")
                if revision is None:
                    row = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
                    if row is None:
                        raise RecipeError("recipe was not found")
                    return self._record(connection, row)
                if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                    raise RecipeError("revision must be a positive integer")
                version = connection.execute("SELECT status, document, created_at FROM revisions WHERE recipe_id=? AND revision=?", (recipe_id, revision)).fetchone()
                current = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
                if version is None or current is None:
                    raise RecipeError("recipe revision was not found")
                result = _stored_recipe_document(version["document"])
                result["recipe_digest"] = _hash(result)
                result.update({"id": recipe_id, "revision": revision, "status": current["status"], "revision_status": version["status"], "created_at": current["created_at"], "updated_at": version["created_at"], "created_via": current["created_via"], "content_fingerprint": content_fingerprint(result), "recipe_key": f"bank:{recipe_id}", "library_recipe_ref": {"library_id": "builtin", "recipe_id": recipe_id, "version": str(revision)}})
                favorite = self._favorite_state(connection, recipe_id)
                result.update({key: favorite[key] for key in ("library_id", "is_favorite", "favorite_revision")})
                result.update(self._entry_metadata(connection, recipe_id))
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def search(
        self,
        query: Any = "",
        *,
        limit: Any = 10,
        include_archived: bool = False,
        favorites_only: bool = False,
        entry_origin: str | None = None,
        offset: int = 0,
        status_filter: str | None = None,
        category: str | None = None,
        group_ranks: Mapping[str, int] | None = None,
        rotation_pivot: str | None = None,
    ) -> list[dict[str, Any]]:
        """group_ranks orders pages by source group first: "own" and
        "collection:<pack_id>" map to a rank (lower first, 1 when unlisted)."""
        text = _bounded_text(query, "query", maximum=200) or ""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise RecipeError("limit must be between one and 50")
        if not isinstance(include_archived, bool) or not isinstance(favorites_only, bool):
            raise RecipeError("recipe search filters must be true or false")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise RecipeError("search offset must be a non-negative integer")
        if entry_origin is not None and entry_origin not in ("user", "bundled", "collection", "unknown"):
            raise RecipeError("entry_origin must be user, bundled, collection or unknown")
        if status_filter not in {None, "active", "draft", "archived"}:
            raise RecipeError("invalid recipe status filter")
        if category is not None:
            normalize_categories([category])
        terms = list(dict.fromkeys(_normalized_text(text).split()))
        if len(terms) > 12 or any("\x00" in term for term in terms):
            raise RecipeError("recipe search accepts at most twelve bounded text terms")
        long_terms = [term for term in terms if len(term) >= 3]
        conditions, parameters = [], []
        if long_terms:
            conditions.append("recipes.rowid IN (SELECT rowid FROM recipe_search WHERE recipe_search MATCH ?)")
            parameters.append(" AND ".join('"' + term.replace('"', '""') + '"' for term in long_terms))
        for term in terms:
            if len(term) < 3:
                conditions.append("instr(search_text, ?) > 0")
                parameters.append(term)
        filter_sql = " AND ".join(conditions) or "1"
        status = "" if include_archived else "AND status != 'archived'"
        if status_filter is not None:
            status += " AND status = ?"
        favorite = (
            "AND EXISTS (SELECT 1 FROM recipe_favorites AS favorite "
            "WHERE favorite.library_id='builtin' AND favorite.recipe_id=recipes.id "
            "AND favorite.is_favorite=1)"
            if favorites_only else ""
        )
        origin_filter = "AND EXISTS (SELECT 1 FROM recipe_entry_metadata m WHERE m.recipe_id=recipes.id AND m.entry_origin=?)" if entry_origin is not None else ""
        category_filter = "AND EXISTS (SELECT 1 FROM json_each(recipes.document, '$.categories') WHERE value=?)" if category is not None else ""
        rank_sql, rank_args = "1", []
        if group_ranks:
            cases = []
            for group, rank in group_ranks.items():
                if group == "own":
                    cases.append("WHEN m.pack_id IS NULL THEN ?")
                    rank_args.append(rank)
                elif group.startswith("collection:"):
                    cases.append("WHEN m.pack_id = ? THEN ?")
                    rank_args.extend((group.removeprefix("collection:"), rank))
            if cases:
                rank_sql = (f"COALESCE((SELECT CASE {' '.join(cases)} ELSE 1 END FROM recipe_entry_metadata m "
                            "WHERE m.recipe_id=recipes.id), ?)")
                rank_args.append(group_ranks.get("own", 1))
        filters = f"WHERE {filter_sql} {status} {favorite} {origin_filter} {category_filter}"
        filter_args = [*parameters, *([status_filter] if status_filter is not None else []),
                       *([entry_origin] if entry_origin is not None else []), *([category] if category is not None else [])]
        if rotation_pivot is None:
            order = f"{rank_sql}, " if rank_args else ""
            sql = f"SELECT * FROM recipes {filters} ORDER BY {order}updated_at DESC,id LIMIT ? OFFSET ?"
            args = [*filter_args, *rank_args]
        else:
            if re.fullmatch(r"rec_[0-9a-f]{24}", rotation_pivot) is None:
                raise RecipeError("invalid bank rotation pivot")
            # Three preferred, two normal and one occasional per cycle if all
            # three tiers have enough matches. Rotate inside each tier.
            sql = f"""WITH matches AS (SELECT id,{rank_sql} AS tier FROM recipes {filters}),
                numbered AS (SELECT id,tier,row_number() OVER
                  (PARTITION BY tier ORDER BY (id < ?),id) - 1 AS seq FROM matches)
                SELECT recipes.* FROM numbered JOIN recipes USING(id)
                ORDER BY seq / (3-tier), tier, seq LIMIT ? OFFSET ?"""
            args = [*rank_args, *filter_args, rotation_pivot]
        try:
            with self._connection() as connection:
                connection.execute("BEGIN")
                rows = connection.execute(sql, (*args, limit, offset)).fetchall()
                return [self._record(connection, row) for row in rows]
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def entry_group_counts(self) -> dict[str, int]:
        """Recipes that are not archived, per source group of the bank."""
        if not self.path.exists():
            return {}  # Showing settings does not create an empty bank.
        try:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT m.pack_id AS pack_id, COUNT(*) AS recipes FROM recipes r "
                    "LEFT JOIN recipe_entry_metadata m ON m.recipe_id=r.id "
                    "WHERE r.status != 'archived' GROUP BY m.pack_id").fetchall()
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        return {("own" if row["pack_id"] is None else f"collection:{row['pack_id']}"): row["recipes"] for row in rows}

    def favorite_discovery(self, discovery_ref: Any, *, idempotency_key: Any, provider: str) -> dict[str, Any]:
        """One local transaction saves the exact snapshot and its favorite intent."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            saved = self.save_discovery(discovery_ref, _transaction=connection)
            if saved.get("conflict"):
                return {"saved": False, "recipe": saved, "conflict": saved["conflict"]}
            key = self._idempotency_key(idempotency_key)
            if key is None:
                raise RecipeError("idempotency_key is required")
            request_hash = _hash({
                "library_id": "builtin", "recipe_id": saved["id"],
                "is_favorite": True, "expected_favorite_revision": None,
            })
            if self._idem(connection, key, "set_favorite", request_hash) is None:
                if problem := recipe_provider_problem(saved, provider):
                    raise RecipeError(problem)
            favorite = self.set_favorite(saved["library_recipe_ref"], True, idempotency_key=key, _transaction=connection)
            return {**favorite, "recipe": {**saved, "is_favorite": True, "favorite_revision": favorite["favorite_revision"]}}

    def set_favorite(
        self,
        library_recipe_ref: Any,
        is_favorite: Any,
        *,
        expected_favorite_revision: Any = None,
        idempotency_key: Any,
        dispatch_before: str | None = None,
        _transaction=None,
    ) -> dict[str, Any]:
        reference = validate_library_recipe_ref(library_recipe_ref)
        if reference["library_id"] != "builtin":
            raise RecipeError("recipe favorites are supported only for the builtin library")
        if not isinstance(is_favorite, bool):
            raise RecipeError("is_favorite must be true or false")
        if expected_favorite_revision is not None and (
            isinstance(expected_favorite_revision, bool)
            or not isinstance(expected_favorite_revision, int)
            or expected_favorite_revision < 0
        ):
            raise RecipeError("expected_favorite_revision must be a non-negative integer")
        key = self._idempotency_key(idempotency_key)
        if key is None:
            raise RecipeError("idempotency_key is required")
        recipe_id = reference["recipe_id"]
        request_hash = _hash({
            "library_id": "builtin",
            "recipe_id": recipe_id,
            "is_favorite": is_favorite,
            "expected_favorite_revision": expected_favorite_revision,
        })
        try:
            with (nullcontext(_transaction) if _transaction is not None else self._connection()) as connection:
                if _transaction is None:
                    connection.execute("BEGIN IMMEDIATE")
                recipe = connection.execute(
                    "SELECT id, revision FROM recipes WHERE id=?", (recipe_id,)
                ).fetchone()
                if recipe is None:
                    raise RecipeError("recipe was not found")
                if connection.execute(
                    "SELECT 1 FROM library_operations WHERE idempotency_key=? LIMIT 1",
                    (key,),
                ).fetchone() is not None:
                    raise RecipeError(
                        "idempotency key was already used with different content"
                    )
                if existing := self._idem(connection, key, "set_favorite", request_hash):
                    existing.pop("created", None)
                    return existing
                current = self._favorite_state(connection, recipe_id)
                if (
                    expected_favorite_revision is not None
                    and expected_favorite_revision != current["favorite_revision"]
                ):
                    raise RecipeError(
                        "favorite revision conflict; current favorite revision is "
                        f"{current['favorite_revision']}"
                    )
                if dispatch_before is not None and datetime.now(timezone.utc) >= datetime.fromisoformat(dispatch_before):
                    raise RecipeError("migration confirmation expired")
                changed = current["is_favorite"] != is_favorite
                if changed:
                    timestamp = _now()
                    favorite_revision = current["favorite_revision"] + 1
                    connection.execute("""
                        INSERT INTO recipe_favorites(
                            library_id, recipe_id, is_favorite, favorite_revision,
                            created_at, updated_at
                        ) VALUES('builtin',?,?,?,?,?)
                        ON CONFLICT(library_id, recipe_id) DO UPDATE SET
                            is_favorite=excluded.is_favorite,
                            favorite_revision=excluded.favorite_revision,
                            updated_at=excluded.updated_at
                    """, (
                        recipe_id, int(is_favorite), favorite_revision,
                        current["favorite_created_at"] or timestamp, timestamp,
                    ))
                    current = self._favorite_state(connection, recipe_id)
                result = {
                    "library_id": "builtin",
                    "library_recipe_ref": {
                        "library_id": "builtin",
                        "recipe_id": recipe_id,
                        "version": str(recipe["revision"]),
                    },
                    "is_favorite": current["is_favorite"],
                    "favorite_revision": current["favorite_revision"],
                    "created_at": current["favorite_created_at"],
                    "updated_at": current["favorite_updated_at"],
                }
                if not changed:
                    result["idempotent"] = True
                self._store_idem(connection, key, "set_favorite", request_hash, result)
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    @staticmethod
    def _delete_recipe_rows(connection: sqlite3.Connection, recipe_id: str) -> None:
        """Remove one built-in identity and its exact local bindings in a caller transaction."""
        connection.execute(
            "DELETE FROM discovery_bindings WHERE destination='builtin' AND recipe_id=?",
            (recipe_id,),
        )
        connection.execute(
            "DELETE FROM library_mappings WHERE library_id='builtin' AND recipe_id=?",
            (recipe_id,),
        )
        connection.execute(
            "UPDATE library_operations SET discovery_ref=NULL, status='failed', "
            "result_metadata=NULL, provider_recipe_id=NULL, provider_version=NULL, "
            "error_code='recipe_deleted', "
            "error_text='built-in recipe was permanently deleted', updated_at=? "
            "WHERE library_id='builtin' AND provider_recipe_id=?",
            (_now(), recipe_id),
        )
        connection.execute("DELETE FROM revisions WHERE recipe_id=?", (recipe_id,))
        connection.execute("DELETE FROM metadata WHERE key=?", ('pack-resolution:' + recipe_id,))
        # recipe_favorites and recipe_entry_metadata cascade only for this exact id.
        connection.execute("DELETE FROM recipes WHERE id=?", (recipe_id,))

    @staticmethod
    def _tombstone_recipe_idempotency(
        connection: sqlite3.Connection, recipe_ids: set[str]
    ) -> None:
        """Keep replay fencing while removing stale full-recipe responses."""
        if not recipe_ids:
            return
        replacements = []
        for row in connection.execute("SELECT key,response_json FROM idempotency"):
            try:
                response = json.loads(row["response_json"])
            except (json.JSONDecodeError, TypeError, RecursionError) as exc:
                raise RecipeError("recipe bank is unavailable") from exc
            if not isinstance(response, Mapping):
                raise RecipeError("recipe bank is unavailable")
            response_recipe_id = response.get("id")
            reference = response.get("library_recipe_ref")
            if isinstance(reference, Mapping) and reference.get("library_id") == "builtin":
                response_recipe_id = reference.get("recipe_id")
            if isinstance(response_recipe_id, str) and response_recipe_id in recipe_ids:
                replacements.append((_canonical({"id": response_recipe_id}), row["key"]))
        connection.executemany(
            "UPDATE idempotency SET response_json=? WHERE key=?", replacements
        )

    def delete_absent_pack_records(
        self, *, pack_id: Any, present_recipe_ids: Iterable[Any],
        entry_origin: str = "bundled",
    ) -> list[dict[str, Any]]:
        """Delete same-origin identities absent from an authoritative pack snapshot."""
        pack_id = _bounded_text(pack_id, "pack_id", required=True, maximum=128)
        if entry_origin not in {"bundled", "collection"}:
            raise RecipeError("pack entry_origin must be bundled or collection")
        if isinstance(present_recipe_ids, (str, bytes, Mapping)):
            raise RecipeError("present pack recipe ids must be an iterable of identities")
        present = set()
        try:
            for value in present_recipe_ids:
                present.add(_bounded_text(value, "pack recipe_id", required=True, maximum=256))
                if len(present) > MAX_IMPORT_RECORDS:
                    raise RecipeError(f"pack reconciliation exceeds {MAX_IMPORT_RECORDS} recipes")
        except TypeError as exc:
            raise RecipeError("present pack recipe ids must be an iterable of identities") from exc
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute("""
                    SELECT r.id, r.name, r.revision, r.status, r.content_hash,
                           m.pack_recipe_id, m.baseline_hash,
                           coalesce(f.is_favorite, 0) AS is_favorite
                    FROM recipe_entry_metadata m
                    JOIN recipes r ON r.id=m.recipe_id
                    LEFT JOIN recipe_favorites f
                      ON f.library_id='builtin' AND f.recipe_id=r.id
                    WHERE m.entry_origin=? AND m.pack_id=?
                    ORDER BY m.pack_recipe_id
                """, (entry_origin, pack_id)).fetchall()
                deleted = []
                removed_rows = [row for row in rows if row["pack_recipe_id"] not in present]
                self._tombstone_recipe_idempotency(
                    connection, {row["id"] for row in removed_rows}
                )
                for row in removed_rows:
                    deleted.append({
                        "recipe_id": row["pack_recipe_id"],
                        "bank_recipe_id": row["id"],
                        "name": row["name"],
                        "bank_revision": row["revision"],
                        "status": row["status"],
                        "was_favorite": bool(row["is_favorite"]),
                        "locally_modified": row["content_hash"] != row["baseline_hash"],
                    })
                    self._delete_recipe_rows(connection, row["id"])
                return deleted
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def count_pack_records(self, pack_id: Any, *, entry_origin: str = "bundled") -> int:
        """Count entries carrying one exact managed origin and pack identity."""
        pack_id = _bounded_text(pack_id, "pack_id", required=True, maximum=128)
        if entry_origin not in {"bundled", "collection"}:
            raise RecipeError("pack entry_origin must be bundled or collection")
        try:
            with self._connection() as connection:
                return connection.execute(
                    "SELECT count(*) FROM recipe_entry_metadata "
                    "WHERE entry_origin=? AND pack_id=?",
                    (entry_origin, pack_id),
                ).fetchone()[0]
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def referenced_asset_ids(self) -> set[str]:
        """Conservatively find managed asset references in all retained bank text.

        This scans the actual schema rather than a hand-maintained list of JSON
        columns. False positives only retain an extra file; they can never make
        collection removal delete an asset referenced by durable bank state.
        """
        def quoted(identifier: str) -> str:
            return '"' + identifier.replace('"', '""') + '"'

        references: set[str] = set()
        try:
            with self._connection() as connection:
                tables = [row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_schema "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )]
                for table in tables:
                    columns = [
                        row[1]
                        for row in connection.execute(f"PRAGMA table_info({quoted(table)})")
                        if "TEXT" in str(row[2]).upper()
                    ]
                    if not columns:
                        continue
                    selected = ",".join(quoted(column) for column in columns)
                    for row in connection.execute(f"SELECT {selected} FROM {quoted(table)}"):
                        for value in row:
                            if isinstance(value, str):
                                references.update(MANAGED_ASSET_REFERENCE.findall(value))
            return references
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank asset references are unavailable") from exc

    def compact(self) -> dict[str, Any]:
        """Reclaim free SQLite pages while the installation is owned offline."""
        try:
            with self._connection() as connection:
                checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if checkpoint is not None and checkpoint[0] != 0:
                    raise RecipeError("recipe bank WAL could not be checkpointed")
                page_size = connection.execute("PRAGMA page_size").fetchone()[0]
                free_pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
                before = self.path.stat().st_size
                if free_pages:
                    connection.execute("VACUUM")
                    checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint is not None and checkpoint[0] != 0:
                        raise RecipeError("compacted recipe bank WAL could not be checkpointed")
                os.chmod(self.path, 0o600)
                after = self.path.stat().st_size
                return {
                    "before_bytes": before,
                    "after_bytes": after,
                    "reclaimed_bytes": max(0, before - after),
                    "free_bytes_before": free_pages * page_size,
                    "compacted": bool(free_pages),
                }
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank compaction failed") from exc

    def restore_pack_deletion(self, deletion):
        key = tuple(deletion[field] for field in ("entry_origin", "pack_id", "pack_recipe_id"))
        with self._connection(restore=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM recipe_entry_metadata WHERE pack_id=? AND pack_recipe_id=?", key[1:]).fetchone():
                return "conflict"
            prior = connection.execute("SELECT entry_origin,source_digest,deletion_id FROM pack_deletions WHERE pack_id=? AND pack_recipe_id=?", key[1:]).fetchone()
            values = (deletion["source_digest"], deletion["deletion_id"])
            if prior:
                return "unchanged" if tuple(prior) == (key[0], *values) else "conflict"
            connection.execute("INSERT INTO pack_deletions VALUES(?,?,?,?,?)", (*key, *values))
            return "created"

    def allow_pack_reintroduction(self, pack_id, pack_recipe_id, deletion_id):
        """Explicitly forget one exact deletion. A separate pack import creates it."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("DELETE FROM pack_deletions WHERE pack_id=? AND pack_recipe_id=? AND deletion_id=?",
                                  (pack_id, pack_recipe_id, deletion_id)).rowcount != 1:
                raise RecipeError("collection deletion changed or does not match the reviewed identity")
        return {"reintroduction_allowed": True}

    def delete(self, recipe_id: Any, expected_revision: Any) -> dict[str, Any]:
        """Permanently remove one exact built-in recipe and its local identity metadata."""
        recipe_id = _bounded_text(recipe_id, "recipe_id", required=True, maximum=80)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise RecipeError("expected_revision must be a positive integer")
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                current = connection.execute(
                    "SELECT revision FROM recipes WHERE id=?", (recipe_id,)
                ).fetchone()
                if current is None:
                    raise RecipeError("recipe was not found")
                if current["revision"] != expected_revision:
                    raise RecipeError(f"recipe revision conflict; current revision is {current['revision']}")
                pack = connection.execute("""SELECT m.entry_origin,m.pack_id,m.pack_recipe_id,r.source_key
                    FROM recipe_entry_metadata m JOIN recipes r ON r.id=m.recipe_id
                    WHERE m.recipe_id=? AND m.entry_origin IN ('bundled','collection')""", (recipe_id,)).fetchone()
                if pack:
                    connection.execute("INSERT INTO pack_deletions VALUES(?,?,?,?,?)",
                                       (*tuple(pack)[:3], _hash(pack["source_key"]), secrets.token_hex(16)))
                self._tombstone_recipe_idempotency(connection, {recipe_id})
                self._delete_recipe_rows(connection, recipe_id)
                return {"library_id": "builtin", "recipe_id": recipe_id, "deleted": True}
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def update(
        self, recipe_id: Any, expected_revision: Any, value: Any, *,
        status: str | None = None, idempotency_key: Any = None,
        trusted_store_product_hints: bool = False,
    ) -> dict[str, Any]:
        recipe_id = _bounded_text(recipe_id, "recipe_id", required=True, maximum=80)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise RecipeError("expected_revision must be a positive integer")
        if status is not None and (not isinstance(status, str) or status not in {"active", "draft"}):
            raise RecipeError("recipe status must be active or draft")
        recipe = normalize_recipe(
            value, trusted_store_product_hints=trusted_store_product_hints,
        )
        key = self._idempotency_key(idempotency_key)
        request_hash = _hash({"recipe_id": recipe_id, "expected_revision": expected_revision, "recipe": recipe, "status": status})
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if existing := self._idem(connection, key, "update", request_hash):
                    return existing
                current = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
                if current is None:
                    raise RecipeError("recipe was not found")
                if current["revision"] != expected_revision:
                    raise RecipeError(f"recipe revision conflict; current revision is {current['revision']}")
                previous = _stored_recipe_document(current["document"])
                if recipe_source_provider(previous) is not None:
                    bind_recipe_source(recipe, prior=previous)
                validate_recipe_image(recipe, self.assets, prior=_stored_recipe_document(current["document"]))
                retained_identity = current["source_key"]
                qualified = isinstance(retained_identity, str) and retained_identity.startswith(("import:v1:", "adapt:v1:", "migration:"))
                identity = retained_identity if qualified else source_key(recipe)
                collision = (connection.execute("SELECT * FROM recipes WHERE source_key=?", (identity,)).fetchone()
                             if qualified else self._source_duplicate(connection, recipe))
                if collision is not None and collision["id"] != recipe_id:
                    raise RecipeError("source identity already belongs to another recipe")
                revision = expected_revision + 1
                updated_at = _now()
                fingerprint = content_fingerprint(recipe)
                next_status = status or current["status"]
                cursor = connection.execute(
                    "UPDATE recipes SET revision=?, status=?, name=?, search_text=?, source_key=?, content_fingerprint=?, content_hash=?, document=?, updated_at=? WHERE id=? AND revision=?",
                    (revision, next_status, recipe["name"], self._search_text(recipe), identity, fingerprint, _hash(recipe), _canonical(recipe), updated_at, recipe_id, expected_revision),
                )
                if cursor.rowcount != 1:
                    raise RecipeError("recipe revision conflict")
                connection.execute("INSERT INTO revisions VALUES(?,?,?,?,?)", (recipe_id, revision, next_status, _canonical(recipe), updated_at))
                result = self._record(connection, connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone(), created=False)
                self._store_idem(connection, key, "update", request_hash, result)
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def archive(self, recipe_id: Any, expected_revision: Any = None, *, idempotency_key: Any = None, restore: bool = False) -> dict[str, Any]:
        recipe_id = _bounded_text(recipe_id, "recipe_id", required=True, maximum=80)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise RecipeError("expected_revision must be a positive integer")
        action = "restore" if restore else "archive"
        key = self._idempotency_key(idempotency_key)
        request_hash = _hash({"recipe_id": recipe_id, "expected_revision": expected_revision})
        try:
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if existing := self._idem(connection, key, action, request_hash):
                    return existing
                current = connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
                if current is None:
                    raise RecipeError("recipe was not found")
                if current["revision"] != expected_revision:
                    raise RecipeError(f"recipe revision conflict; current revision is {current['revision']}")
                if current["status"] != "archived" and restore:
                    raise RecipeError("restore requires the current archived revision")
                if current["status"] == "archived" and not restore:
                    result = self._record(connection, current, created=False)
                    result["idempotent"] = True
                else:
                    next_status = "archived"
                    if restore:
                        prior = connection.execute("SELECT status FROM revisions WHERE recipe_id=? AND status IN ('active','draft') "
                                                   "ORDER BY revision DESC LIMIT 1", (recipe_id,)).fetchone()
                        # Legacy imported archives with no earlier status need review.
                        next_status = prior["status"] if prior else "draft"
                    revision = current["revision"] + 1
                    updated_at = _now()
                    connection.execute("UPDATE recipes SET revision=?, status=?, updated_at=? WHERE id=?", (revision, next_status, updated_at, recipe_id))
                    connection.execute("INSERT INTO revisions VALUES(?,?,?,?,?)", (recipe_id, revision, next_status, current["document"], updated_at))
                    result = self._record(connection, connection.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone(), created=False)
                self._store_idem(connection, key, action, request_hash, result)
                return result
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc

    def import_records(self, records: Iterable[Any], *, dry_run: bool = False, default_status: str = "active", provider: str | None = None, import_intent: str | None = None) -> dict[str, Any]:
        if default_status not in {"active", "draft"}:
            raise RecipeError("default import status is invalid")
        import_intent = self._idempotency_key(import_intent)
        conflicts = []
        created = skipped = warnings = 0
        try:
            if dry_run:
                connection = sqlite3.connect(":memory:", timeout=2.0)
                if self.path.exists():
                    source = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
                    try:
                        source.backup(connection)
                    finally:
                        source.close()
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout=2000")
                self._schema(connection)
                connection.commit()
            else:
                connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                for index, value in enumerate(records, start=1):
                    if index > MAX_IMPORT_RECORDS:
                        raise RecipeError(f"import exceeds {MAX_IMPORT_RECORDS} recipes")
                    if isinstance(value, Mapping) and isinstance(value.get("recipe"), Mapping):
                        recipe_value = value["recipe"]
                        status = str(value.get("status") or default_status)
                        key = self._idempotency_key(value.get("idempotency_key"))
                    else:
                        recipe_value = value
                        status = default_status
                        key = None
                    if status not in {"active", "draft"}:
                        raise RecipeError(f"record {index} has an invalid status")
                    recipe = self.prepare_input(recipe_value, _transaction=connection)
                    required = recipe_source_provider(recipe)
                    if required is not None and provider != required:
                        raise RecipeError(f"recipe requires {required.upper()} as the selected grocery provider for import")
                    implicit = key is None
                    if implicit:
                        key = f"import:{_hash(recipe)}" if import_intent is None else f"import-intent:{_hash([import_intent, recipe])}"
                    try:
                        result = self._save(connection, recipe, status, key, "import")
                    except _ReplayConflict:
                        if not implicit:
                            raise
                        conflicts.append({"record": index, "status": "prior_import_conflict",
                                          "next": "Review this record and use a new explicit import intent to import it again."})
                        skipped += 1
                        continue
                    if result.get("created"):
                        created += 1
                    else:
                        skipped += 1
                    if result.get("duplicate_warning"):
                        warnings += 1
                if dry_run:
                    connection.rollback()
                else:
                    connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise RecipeError("recipe bank is unavailable") from exc
        return {"dry_run": dry_run, "created": created, "skipped": skipped, "duplicate_warnings": warnings, **({"conflicts": conflicts} if conflicts else {})}

    def backup(self, destination: Path | str) -> Path:
        destination = Path(destination)
        if destination.exists():
            raise RecipeError("backup destination already exists")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            raise RecipeError("recipe bank does not exist")
        try:
            source = self._connect()
            target = sqlite3.connect(str(destination))
            try:
                source.backup(target)
            finally:
                target.close()
                source.close()
            os.chmod(destination, 0o600)
        except sqlite3.Error as exc:
            if destination.exists():
                destination.unlink()
            raise RecipeError("recipe bank backup failed") from exc
        return destination

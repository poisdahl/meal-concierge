"""Observed retailer recipe reads; no account, product or cart authority."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import re
from typing import Any, Mapping
from unicodedata import normalize
from urllib.parse import unquote, urlencode, urlsplit

from core import HouseholdError


MENY_ORIGIN = "https://meny.no"
MENY_RECIPE_SEARCH = "https://search.trumfnetthandel.prod.trumf.cloud/search/all/1300"
_MAX_MENY_RECIPE_RESPONSE = 1_000_000
_MENY_RECIPE_SLUG = re.compile(r"[A-Za-z0-9_-]+")
_MENY_RECIPE_TIMES = {1: "20 min", 2: "20-40 min", 3: "40-60 min", 4: "60+ min"}
_MENY_RECIPE_DIFFICULTIES = {1: "Enkel", 2: "Middels", 3: "Vanskelig"}
MAX_DETAIL_BYTES = 256 * 1024
MENY_RECIPE_CAPABILITIES = {
    "detail": "website_jsonld",
    "native_portions": "unsupported",
    "product_associations": "unsupported",
    "native_cart": "unsupported",
}


class _ScriptText(HTMLParser):
    """Collect inert script text from one already bounded public page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._current: list[str] | None = None
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._current is not None:
            self.scripts.append("".join(self._current))
            self._current = None


def _fetch_retail_webpage(url: str) -> tuple[dict[str, Any], bytes]:
    """Fetch once so culinary JSON-LD and Oda's direct associations share evidence."""
    from recipe_import_readers import MAX_WEBPAGE_BYTES, read_webpage
    from recipe_import_sources import _get_bytes, _source_result, RecipeImportSourceError

    raw, content_type = _get_bytes(
        url, maximum=MAX_WEBPAGE_BYTES, accept="text/html, application/xhtml+xml"
    )
    if content_type not in {"text/html", "application/xhtml+xml"}:
        raise RecipeImportSourceError("public recipe source must return HTML")
    result = read_webpage(raw, source_url=url)
    result["recipes"] = [
        _source_result(record, {"kind": "web", "url": url})
        for record in result["recipes"]
    ]
    result["fetch_method"] = "direct"
    return result, raw


def _oda_product_hints(raw: bytes) -> list[dict[str, Any]]:
    """Read only directly linked ingredient/product facts from Oda's page state.

    These are source hints, not product observations: no price, package,
    availability or quantity claim crosses this boundary.
    """
    try:
        page = raw.decode("utf-8")
    except UnicodeError as exc:
        raise HouseholdError("Oda recipe page encoding changed") from exc
    parser = _ScriptText()
    try:
        parser.feed(page)
    except (ValueError, RecursionError) as exc:
        raise HouseholdError("Oda recipe page state changed") from exc
    decoder = json.JSONDecoder()
    association_rows: list[Any] | None = None
    prefix = "self.__next_f.push("
    marker = '"ingredients":'
    for script in parser.scripts:
        if not script.startswith(prefix) or not script.endswith(")"):
            continue
        try:
            frame = json.loads(script[len(prefix):-1])
        except (ValueError, RecursionError):
            continue
        if not isinstance(frame, list) or len(frame) != 2 or not isinstance(frame[1], str):
            continue
        state = frame[1]
        position = 0
        while True:
            position = state.find(marker, position)
            if position < 0:
                break
            start = position + len(marker)
            try:
                rows, end = decoder.raw_decode(state, start)
            except (ValueError, RecursionError):
                position = start
                continue
            position = end
            if not isinstance(rows, list) or not rows:
                continue
            if not any(isinstance(row, Mapping) and "product" in row and "ingredient" in row for row in rows):
                continue
            if association_rows is not None:
                raise HouseholdError("Oda recipe product associations are ambiguous")
            association_rows = rows
    if association_rows is None:
        return []

    def association_text(value: Any) -> str:
        if not isinstance(value, str):
            raise HouseholdError("Oda recipe product association changed")
        text = " ".join(value.split())
        if not text or len(text.encode("utf-8")) > 300 or "\x00" in text:
            raise HouseholdError("Oda recipe product association changed")
        return text

    hints = []
    seen_ingredients: set[int] = set()
    for row in association_rows:
        if not isinstance(row, Mapping):
            raise HouseholdError("Oda recipe product association changed")
        ingredient, product = row.get("ingredient"), row.get("product")
        if not isinstance(ingredient, Mapping) or not isinstance(product, Mapping):
            raise HouseholdError("Oda recipe product association changed")
        ingredient_id, product_id = ingredient.get("id"), product.get("id")
        title = association_text(ingredient.get("title"))
        name = association_text(product.get("fullName"))
        url = product.get("frontUrl")
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (
            type(ingredient_id) is not int or ingredient_id <= 0 or ingredient_id in seen_ingredients
            or type(product_id) is not int or product_id <= 0
            or parsed is None or parsed.scheme != "https"
            or parsed.hostname not in {"oda.com", "www.oda.com"}
            or parsed.netloc != parsed.hostname or parsed.query or parsed.fragment
            or re.fullmatch(rf"/no/products/{product_id}-[A-Za-z0-9._~-]+/", parsed.path) is None
        ):
            raise HouseholdError("Oda recipe product association changed")
        seen_ingredients.add(ingredient_id)
        hints.append({
            "ingredient_id": ingredient_id,
            "ingredient": title,
            "provider": "oda",
            "product_ref": product_id,
            "name": name,
            "url": url,
            "relationship": "source_recipe_association",
        })
    return hints


def _attach_oda_product_hints(candidate: dict[str, Any], hints: list[dict[str, Any]]) -> None:
    """Attach only unambiguous title-linked hints to their source ingredient row."""
    def normalized(value: Any) -> str:
        return " ".join(re.sub(r"\s*,\s*", " ", str(value or "").casefold()).split())

    ingredients = [
        ingredient for ingredient in candidate.get("ingredients", [])
        if isinstance(ingredient, dict)
    ]
    assigned: set[int] = set()
    for hint in hints:
        title = normalized(hint["ingredient"])
        rows = [
            ingredient for ingredient in ingredients
            if normalized(ingredient.get("item")) == title
            or normalized(ingredient.get("original_text")).endswith(" " + title)
        ]
        if len(rows) != 1 or id(rows[0]) in assigned:
            continue
        rows[0]["_store_product_hint"] = {
            key: hint[key]
            for key in ("provider", "product_ref", "name", "url", "relationship")
        }
        assigned.add(id(rows[0]))


def meny_recipe_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512:
        raise HouseholdError("MENY recipe_id must be an exact recipe search path")
    decoded = unquote(value)
    if (
        re.fullmatch(r"/oppskrifter/[A-Za-z0-9._~%/-]+", value) is None
        or re.search(r"%(?![0-9a-fA-F]{2})", value)
        or "//" in decoded or "\\" in decoded
        or any(part in {".", ".."} for part in decoded.split("/"))
        or any(ord(character) < 32 for character in decoded)
        or any(character in decoded for character in "?#%")
    ):
        raise HouseholdError("MENY recipe_id must be an exact recipe search path")
    return value


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ValueError("non-finite JSON value")


def _text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise HouseholdError(f"MENY recipe {field} changed")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise HouseholdError(f"MENY recipe {field} changed") from exc
    return value


def _meny_recipe_summary(document: Mapping[str, Any], name: str) -> str:
    """Match the culinary facts in MENY's search card."""
    time_estimate = document.get("timeEstimate")
    difficulty = document.get("difficultyEstimate")
    rating = document.get("avgRating")
    if time_estimate is None:
        time_estimate = 2  # The card defaults to 20-40 minutes.
    if (type(time_estimate) is not int or time_estimate not in _MENY_RECIPE_TIMES
            or difficulty is not None and (type(difficulty) is not int or not 0 <= difficulty <= 3)
            or rating is not None and (type(rating) not in (int, float) or not (rating == 0 or 1 <= rating <= 5))):
        raise HouseholdError("MENY public recipe card metadata changed")
    parts = []
    if rating:
        displayed = int(rating) if rating == int(rating) else rating
        parts.append(f"{displayed} av 5 stjerner")
    parts.extend((name, _MENY_RECIPE_TIMES[time_estimate], "|"))
    if difficulty:
        parts.append(_MENY_RECIPE_DIFFICULTIES[difficulty])
    return " ".join(parts)


def read_meny_recipe_search(query: str, limit: int, *, timeout: float, fetch=None) -> list[dict[str, str]]:
    """Read the ranked, bounded first page of MENY's public recipe search."""
    if fetch is None:
        from recipe_import_sources import _get_bytes as fetch

    try:
        params = urlencode({"query": query, "include": "recipes", "page": 1, "size": limit})
        raw, content_type = fetch(f"{MENY_RECIPE_SEARCH}?{params}", maximum=_MAX_MENY_RECIPE_RESPONSE,
                                  timeout=timeout, accept="application/json")
        if content_type != "application/json":
            raise ValueError("recipe search did not return JSON")
        data = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise HouseholdError("MENY public recipe search is unavailable") from exc

    group = data["recipes"] if isinstance(data, dict) and data.keys() == {"recipes"} else None
    total = group.get("totalCount") if isinstance(group, dict) else None
    hits = group.get("hits") if isinstance(group, dict) else None
    if type(total) is not int or total < 0 or not isinstance(hits, list) or len(hits) != min(total, limit):
        raise HouseholdError("MENY public recipe search scope changed")

    result = []
    seen_ids, seen_paths = set(), set()
    for hit in hits:
        document = hit.get("document") if isinstance(hit, dict) else None
        if not isinstance(document, dict) or document.get("type") != "recipe":
            raise HouseholdError("MENY public recipe search returned a different result type")
        identity = _text(hit.get("id"), "search identity", 100)
        if identity != document.get("id") or identity in seen_ids:
            raise HouseholdError("MENY public recipe search identity changed")
        # The first-party recipe card links to /oppskrifter/<parentSlug>/<slug>.
        slug = document.get("slug")
        parent = document.get("parentSlug")
        segments = [slug] if parent in (None, "") else [parent, slug]
        if any(not isinstance(segment, str) or not _MENY_RECIPE_SLUG.fullmatch(segment) for segment in segments):
            raise HouseholdError("MENY public recipe search path changed")
        path = meny_recipe_path("/oppskrifter/" + "/".join(segments))
        if path in seen_paths:
            raise HouseholdError("MENY public recipe search returned a duplicate path")
        seen_ids.add(identity)
        seen_paths.add(path)
        name = " ".join(normalize("NFC", _text(document.get("title"), "search title", 300)).split())
        result.append({"recipe_id": path, "recipe_url": MENY_ORIGIN + path,
                       "name": name, "summary": _meny_recipe_summary(document, name)})
    return result


class _MenyRecipePage(HTMLParser):
    """Collect link and JSON-LD evidence without executing the public page."""

    CDATA_CONTENT_ELEMENTS = (*HTMLParser.CDATA_CONTENT_ELEMENTS, "iframe", "noembed", "noframes",
                              "noscript", "textarea", "title", "xmp")

    def __init__(self) -> None:
        super().__init__()
        self.in_head = False
        self.templates = 0
        self.canonical_urls: list[str] = []
        self.scripts: list[str] = []
        self.current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "plaintext":
            raise HouseholdError("MENY public recipe HTML changed")
        if tag == "template":
            self.templates += 1
        if self.templates:
            return
        if tag == "head":
            self.in_head = True
        elif tag == "link":
            relations = [value for key, value in attrs if key == "rel"]
            if any(value and value.casefold() == "canonical" for value in relations):
                targets = [value for key, value in attrs if key == "href"]
                if (not self.in_head or relations != ["canonical"] or len(targets) != 1
                        or not targets[0] or self.canonical_urls):
                    raise HouseholdError("MENY public recipe canonical link changed")
                self.canonical_urls.append(targets[0])
        elif tag == "script":
            types = [value for key, value in attrs if key == "type"]
            if any(value and value.strip().casefold() == "application/ld+json" for value in types):
                if types != ["application/ld+json"]:
                    raise HouseholdError("MENY public recipe structured data changed")
                self.current = []

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current.append(data)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # HTML ignores the slash on non-void tags. Reject the ambiguous form
        # for elements that can otherwise make inert markup appear active.
        if tag in self.CDATA_CONTENT_ELEMENTS or tag in {"head", "template"}:
            raise HouseholdError("MENY public recipe HTML changed")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "template" and self.templates:
            self.templates -= 1
        elif not self.templates and tag == "head":
            self.in_head = False
        elif tag == "script" and self.current is not None:
            self.scripts.append("".join(self.current))
            self.current = None


def read_meny_recipe_detail(recipe_id: str, *, timeout: float, fetch=None) -> dict[str, Any]:
    if fetch is None:
        from recipe_import_sources import _get_bytes as fetch

    path = meny_recipe_path(recipe_id)
    url = MENY_ORIGIN + path
    try:
        raw, content_type = fetch(url, maximum=_MAX_MENY_RECIPE_RESPONSE, timeout=timeout, accept="text/html")
        if content_type != "text/html":
            raise ValueError("recipe page did not return HTML")
        page = _MenyRecipePage()
        page.feed(raw.decode("utf-8"))
        page.close()
    except (ValueError, RecursionError) as exc:
        raise HouseholdError("MENY public recipe page is unavailable") from exc
    if page.current is not None or page.templates:
        raise HouseholdError("MENY public recipe page is incomplete")
    return meny_recipe_input({"ready": True, "url": url, "canonical_urls": page.canonical_urls,
                              "scripts": page.scripts}, path)


def meny_recipe_jsonld(observation: Any, recipe_id: str) -> dict[str, Any]:
    """Validate one exact page observation before treating its data as source facts."""
    url = MENY_ORIGIN + meny_recipe_path(recipe_id)
    if (
        not isinstance(observation, Mapping)
        or observation.get("ready") is not True
        or observation.get("url") != url
        or observation.get("canonical_urls") != [url]
    ):
        raise HouseholdError("MENY recipe page identity changed")
    scripts = observation.get("scripts")
    if not isinstance(scripts, list) or not 1 <= len(scripts) <= 8:
        raise HouseholdError("MENY recipe structured data changed")
    if any(not isinstance(script, str) for script in scripts):
        raise HouseholdError("MENY recipe structured data changed")
    try:
        if sum(len(script.encode("utf-8")) for script in scripts) > MAX_DETAIL_BYTES:
            raise ValueError("oversized JSON-LD")
        documents = [json.loads(script, object_pairs_hook=_object, parse_constant=_invalid_constant) for script in scripts]
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise HouseholdError("MENY recipe structured data changed") from exc
    pending = list(documents)
    recipes = []
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item.get("@type") == "Recipe" or isinstance(item.get("@type"), list) and "Recipe" in item["@type"]:
                recipes.append(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    if len(recipes) != 1 or not any(recipes[0] is item for item in documents) or recipes[0].get("@type") != "Recipe":
        raise HouseholdError("MENY recipe structured data is missing or ambiguous")
    recipe = recipes[0]
    if recipe.get("@context") != "https://schema.org/" or recipe.get("url") != url:
        raise HouseholdError("MENY recipe structured identity changed")
    _text(recipe.get("name"), "name", 300)
    _text(recipe.get("recipeYield"), "yield", 500)
    _text(recipe.get("inLanguage"), "language", 20)
    for field, limit, text_limit in (("recipeIngredient", 200, 500), ("recipeInstructions", 100, 4000)):
        values = recipe.get(field)
        if not isinstance(values, list) or not 1 <= len(values) <= limit:
            raise HouseholdError(f"MENY recipe {field} changed")
        for value in values:
            _text(value, field, text_limit)
    for field, limit in (("description", 4000), ("dateModified", 100)):
        if recipe.get(field) is not None:
            _text(recipe[field], field, limit)
    author = recipe.get("author")
    if author is not None:
        if not isinstance(author, dict) or author.get("@type") not in ("Organization", "Person"):
            raise HouseholdError("MENY recipe author changed")
        _text(author.get("name"), "author", 300)
    return recipe


def meny_recipe_input(observation: Any, recipe_id: str, *, fetched_at: str | None = None) -> dict[str, Any]:
    """Map observed base quantities into the shared culinary input contract.

    The trusted Application boundary activates full private retailer decoding.
    No downloaded field supplies binding, estimates acceptance or dietary facts.
    """
    source = meny_recipe_jsonld(observation, recipe_id)
    from recipes import source_ingredient_rows, source_yield
    from recipe_quantities import quantity_json, read_quantity
    original_yield = source["recipeYield"]
    yield_value, _ = source_yield(original_yield)
    portions = None
    match = re.fullmatch(r"Antall personer: ([1-9][0-9]{0,2})", original_yield)
    if match:
        portions = int(match[1])
        yield_value.update({"quantity": quantity_json(read_quantity(portions)), "unit": "personer"})
    evidence = {"basis": "source" if portions is not None else "unknown", "input": original_yield}
    encoded = json.dumps(source, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return {
        "schema_version": 2,
        "name": source["name"],
        "language": source["inLanguage"],
        "portions": portions,
        "portions_evidence": evidence,
        "yield": yield_value,
        "ingredients": source_ingredient_rows(source["recipeIngredient"], language=source["inLanguage"]),
        "steps": source["recipeInstructions"],
        "notes": source.get("description"),
        "source_provider": "meny",
        "source": {
            "kind": "meny", "publisher": "MENY", "title": source["name"],
            "author": (source.get("author") or {}).get("name"),
            "url": MENY_ORIGIN + recipe_id, "external_id": recipe_id, "relationship": "original",
        },
        "rights": {"storage": "full", "license": None, "license_url": None,
                   "credit": "Original recipe from MENY; retained for private household use."},
        "external_snapshot": {
            "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
            "content_hash": hashlib.sha256(encoded).hexdigest(),
            "source_revision_id": source.get("dateModified"), "permanent_url": None,
            "changes": "Base recipe text normalized from MENY page JSON-LD; no native scaling or product associations.",
        },
    }


def retail_recipe_id(url, provider):
    from urllib.parse import urlsplit

    parsed = urlsplit(url or "")
    hosts = {"oda": {"oda.com", "www.oda.com"}, "mathem": {"mathem.se", "www.mathem.se"}}
    locale = {"oda": "no", "mathem": "se"}.get(provider)
    match = re.fullmatch(r"/" + str(locale) + r"/recipes/([1-9][0-9]*)-[A-Za-z0-9._~-]+/", parsed.path)
    if (provider in hosts and parsed.scheme == "https" and parsed.hostname in hosts[provider]
            and parsed.netloc == parsed.hostname and not parsed.query and not parsed.fragment and match):
        return match[1]
    return None


def retail_person_servings(candidate, provider):
    """The numeric yield on these exact recipe pages is the displayed person count."""
    from copy import deepcopy
    from recipe_quantities import quantity_json, read_quantity

    yield_text = candidate.get("yield", {}).get("original_text")
    if not isinstance(yield_text, str) or not re.fullmatch(r"[1-9][0-9]{0,2}", yield_text):
        return False
    evidence = {"basis": "source", "input": yield_text}
    candidate["portions"] = int(yield_text)
    candidate["portions_evidence"] = deepcopy(evidence)
    candidate["yield"] = {"original_text": yield_text, "quantity": quantity_json(read_quantity(yield_text)),
        "unit": "portioner" if provider == "mathem" else "porsjoner",
        "evidence": {"quantity": deepcopy(evidence), "unit": deepcopy(evidence)}}
    return True


def retail_web_recipe_input(source_recipe: dict[str, Any], provider: str, *, deadline: float | None = None) -> dict[str, Any]:
    """Bind one observed public Oda/Mathem recipe page to its exact search hit."""
    from copy import deepcopy
    from html import unescape
    from recipes import source_ingredient_rows
    from recipe_import_sources import TIMEOUT
    import time

    source = source_recipe["source"]
    url = source.get("url")
    if retail_recipe_id(url, provider) != str(source.get("external_id")):
        raise HouseholdError("retailer recipe URL must match its exact provider and numeric search identity")
    if deadline is not None and time.monotonic() + TIMEOUT > deadline:
        raise HouseholdError("retailer recipe detail search time budget is exhausted")
    page, raw_page = _fetch_retail_webpage(url)
    rows = page.get("recipes") if isinstance(page, dict) else None
    if not isinstance(page, dict) or page.get("requires_interpretation") or not isinstance(rows, list) or len(rows) != 1:
        raise HouseholdError("retailer recipe page must contain one complete structured recipe")
    candidate = deepcopy(rows[0].get("candidate"))
    if not isinstance(candidate, dict) or candidate.get("source", {}).get("url") != url:
        raise HouseholdError("retailer recipe page identity changed")
    candidate["name"] = unescape(candidate["name"]).strip()
    if candidate["name"] != unescape(source_recipe["name"]).strip():
        raise HouseholdError("retailer recipe title changed; obtain a fresh search reference")
    # These exact /no/ and /se/ pages expose numeric recipeYield as portions,
    # matching the displayed Porsjoner/Portioner selector. Other yield shapes
    # stay unresolved rather than being guessed as servings.
    if not retail_person_servings(candidate, provider):
        raise HouseholdError("retailer recipe portions are not in the verified page format")
    if provider == "mathem":
        # The /se/ locale supplies Swedish units even when JSON-LD omits inLanguage.
        candidate["ingredients"] = source_ingredient_rows(rows[0]["extracted"]["ingredients"], language="sv-SE")
    elif provider == "oda":
        _attach_oda_product_hints(candidate, _oda_product_hints(raw_page))
    candidate["source"].update(kind=provider, publisher=provider.upper(),
        title=candidate["name"], external_id=source["external_id"], relationship="original")
    candidate["source_provider"] = provider
    candidate["rights"]["credit"] = f"Original recipe from {candidate['source']['publisher']}; retained for private household use."
    candidate["external_snapshot"] = {"fetched_at": datetime.now(timezone.utc).isoformat(),
        "content_hash": hashlib.sha256(json.dumps(candidate, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "source_revision_id": None, "permanent_url": None,
        "changes": "Public structured recipe page; verified base portions and metric source measures. Oda ingredient-linked products, when present, are advisory source hints only; no native cart expansion."}
    return candidate

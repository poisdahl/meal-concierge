"""Conservative, fixture-backed grocery product observations."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import math
import re
from typing import Any, Callable, Hashable, Mapping
import unicodedata

import oda_responses
from core import HouseholdError, contains_line_controls


MAX_PRODUCTS = 20
MAX_TEXT_BYTES = 1_000
MAX_MONEY_ORE = 100_000_000

_MENY_SIMPLE_MONEY = re.compile(r"^(?P<whole>0|[1-9]\d{0,6}),(?P<cents>\d{2})\s*kr$", re.IGNORECASE)
_MENY_FROM_MONEY = re.compile(r"^fra\s+(?P<whole>0|[1-9]\d{0,6}),(?P<cents>\d{2})\s*kr$", re.IGNORECASE)
_MENY_ORIGINAL_MONEY = re.compile(r"^f\u00f8r\s+(?P<whole>0|[1-9]\d{0,6}),(?P<cents>\d{2})\s*kr$", re.IGNORECASE)
_MENY_DETAIL_MONEY = re.compile(
    r"^(?:tilbud,\s*n\u00e5\s+)?(?P<whole>0|[1-9]\d{0,6}),(?P<cents>\d{2})\s+kroner"
    r"(?: for (?P<weight>\d{1,6}(?:,\d{1,6})?) (?P<unit>gram|kilo))?(?P<deposit>\s+pluss\s+pant)?\.$",
    re.IGNORECASE,
)
_MENY_DETAIL_ORIGINAL_MONEY = re.compile(
    r"^f\u00f8r\s+(?P<whole>0|[1-9]\d{0,6}),(?P<cents>\d{2})\s+kroner\.$",
    re.IGNORECASE,
)
_ODA_MONEY = re.compile(r"^(?P<whole>0|[1-9]\d{0,6})\.(?P<cents>\d{2})$")
_NUMBER = r"(?:0|[1-9]\d{0,5})(?:[.,]\d{1,6})?"
_PACKAGE_BEFORE_COUNT = re.compile(
    rf"(?<![\w.,])(?P<count>[1-9]\d{{0,2}})\s*[x×]\s*(?P<amount>{_NUMBER})\s*(?P<unit>kg|g|l|ml|stk)(?!\w)",
    re.IGNORECASE,
)
_PACKAGE_AFTER_COUNT = re.compile(
    rf"(?<![\w.,])(?P<amount>{_NUMBER})(?P<unit>kg|g|l|ml|stk)[x\u00d7](?P<count>[1-9]\d{{0,2}})(?!\w)",
    re.IGNORECASE,
)
_PACKAGE_SINGLE = re.compile(
    rf"(?<![\w.,])(?P<amount>{_NUMBER})\s*(?P<unit>kg|g|l|ml|stk)(?!\w)",
    re.IGNORECASE,
)
_VARIABLE = re.compile(
    r"(?<!\w)(?:ca\.?|cirka)(?=\s*\d)|\bpr\.?\s*(?:kg|hg|g|l|dl|ml)\b",
    re.IGNORECASE,
)
_VARIABLE_PACKAGE = re.compile(
    rf"(?P<kind>ca\.?|cirka|omtrent|minst|minimum)\s*"
    rf"(?P<amount>{_NUMBER})\s*(?P<unit>kg|g|l|ml)(?!\w)",
    re.IGNORECASE,
)
# Numeric metadata is recognized by its role, never a product/brand/origin name.
_PACKAGE_METADATA = re.compile(
    r"(?:[0-9]{1,3}(?:[.,][0-9]{1,2})?\s*%(?:\s+fett)?|klasse [1-3]|"
    r"(?:lagret i )?[0-9]{1,2}(?:[–-][0-9]{1,2})? (?:måneder|mnd))", re.IGNORECASE,
)
# "/" joins words only through the description pattern below. Allowing it inside a
# word as well gave every slash two readings and made a failed match exponential.
_PACKAGE_WORD = r"[^\W\d_]+(?:[.'’-][^\W\d_]+)*\.?"
_PACKAGE_DESCRIPTION = re.compile(rf"{_PACKAGE_WORD}(?:(?:\s+|\s*/\s*){_PACKAGE_WORD})*")
# These words change the meaning of a measurement. Unknown names are inert;
# quantity qualifiers, rates and alternative sizes must never supply capacity.
_PACKAGE_QUALIFIER = re.compile(
    r"(?<![\w'’])(?:ca|cirka|omtrent|rundt|anslagsvis|minst|minimum|maks|maximum|maksimum|"
    r"opptil|inntil|under|over|fra|til|eller|om lag|variabel|varierende|varierer|"
    r"avrent|avrunnet|brutto|per|pr|hver|stykket|à|á|a|x|"
    r"poser|pakker|flasker|bokser|bags|packs|bottles|cans|porsjon|porsjoner|serving|servings|"
    r"tilberedt|utblandet|gir|inneholder|contains|prepared|diluted|protein|fett|karbohydrat|"
    r"to|tre|fire|fem|seks|sju|syv|åtte|ni|ti|tolv|"
    r"approx|approximately|about|around|roughly|minimum|maximum|up to|"
    r"variable|drained|gross|each|or|two|three|four|five|six|"
    r"ungefär|runt|cirkavikt|varierande|avrunnen|tillagad|upp till|högst|lägst|"
    r"kg|g|l|ml|stk)(?![\w'’])", re.IGNORECASE,
)
_ODA_DISCOUNT_PREFIX = re.compile(
    r"^maks\s+(?P<count>[1-9]\d{0,2})\s+til\s+nedsatt\s+pris$", re.IGNORECASE
)
_ODA_CUSTOMER_LIMIT_PREFIX = re.compile(
    r"^maks\s+(?P<count>[1-9]\d{0,2})\s+per\s+kunde$", re.IGNORECASE
)
_MULTIBUY = re.compile(r"^(?P<take>[2-9])\s+for\s+(?P<pay>[1-8])$", re.IGNORECASE)
_MENY_MULTI_CAMPAIGN = re.compile(
    r"^del av kampanje: plukk & miks (?P<count>[1-9]\d{0,2})pk brus fra "
    r"[A-Za-z0-9À-ÖØ-öø-ÿ][A-Za-z0-9À-ÖØ-öø-ÿ.\-]{0,49}$",
    re.IGNORECASE,
)
_MEMBER = re.compile(r"\b(?:meny\s+mer|medlem|kupong|coupon)\b", re.IGNORECASE)


def _bounded_text(value: Any, *, required: bool = False, maximum: int = MAX_TEXT_BYTES) -> str | None:
    if value is None:
        if required:
            raise HouseholdError("product observation text is missing")
        return None
    if not isinstance(value, str) or contains_line_controls(value):
        raise HouseholdError("product observation text is invalid")
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if (required and not text) or len(text.encode("utf-8")) > maximum:
        raise HouseholdError("product observation text is invalid")
    return text or None


def _display_text(value: Any, *, maximum: int = MAX_TEXT_BYTES) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFC", value).split())
    return text if text and len(text.encode("utf-8")) <= maximum else None


def _observed_at(value: Any | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if not isinstance(value, str) or len(value) > 64:
        raise HouseholdError("product observation timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HouseholdError("product observation timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HouseholdError("product observation timestamp is invalid")
    return value


def _meny_ore(value: Any) -> int | None:
    text = _display_text(value, maximum=64)
    if text is None:
        return None
    match = _MENY_SIMPLE_MONEY.fullmatch(text)
    if match is None:
        return None
    amount = int(match["whole"]) * 100 + int(match["cents"])
    return amount if amount <= MAX_MONEY_ORE else None


def _meny_pattern_ore(value: Any, pattern: re.Pattern[str]) -> int | None:
    text = _display_text(value, maximum=100)
    if text is None:
        return None
    match = pattern.fullmatch(text)
    if match is None:
        return None
    amount = int(match["whole"]) * 100 + int(match["cents"])
    return amount if amount <= MAX_MONEY_ORE else None


def _meny_detail_price(value: Any, package: Mapping[str, Any] | None) -> tuple[int | None, bool, bool]:
    text = _display_text(value, maximum=100)
    if text is None:
        return None, False, False
    match = _MENY_DETAIL_MONEY.fullmatch(text)
    if match is None:
        return None, False, False
    if match["weight"] is not None:
        detail_weight = _canonical_quantity(match["weight"], "g" if match["unit"].casefold() == "gram" else "kg")
        if not package or package["unit"] != "g" or detail_weight is None:
            return None, False, False
        quantity = package["quantity"]
        if detail_weight[0] != Fraction(quantity["numerator"], quantity["denominator"]):
            return None, False, False
    amount = int(match["whole"]) * 100 + int(match["cents"])
    return (
        amount if amount <= MAX_MONEY_ORE else None,
        match["deposit"] is not None,
        text.casefold().startswith("tilbud, nå "),
    )


def _mathem_ore(value: Any) -> int | None:
    """Accept exact Swedish kronor displays; estimates remain unavailable."""
    if not isinstance(value, str) or len(value) > 100:
        return None
    match = re.fullmatch(r"(0|[1-9]\d{0,6})(?:[,.](\d{2}))?[ \u00a0](?:kr|SEK)", value)
    if match is None:
        match = re.fullmatch(r"(?:kr|SEK)[ \u00a0](0|[1-9]\d{0,6})(?:[,.](\d{2}))?", value)
    if match is None:
        return _oda_ore(value)
    amount = int(match[1]) * 100 + int(match[2] or "0")
    return amount if amount <= MAX_MONEY_ORE else None


def _oda_ore(value: Any) -> int | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = _ODA_MONEY.fullmatch(value)
    if match is None:
        return None
    amount = int(match["whole"]) * 100 + int(match["cents"])
    return amount if amount <= MAX_MONEY_ORE else None


def _fraction(value: str) -> Fraction | None:
    # In store display text, 1.000 / 1,000 can mean one or one thousand.
    # Neither reading is exact package evidence without a declared numeric format.
    if re.fullmatch(r"[1-9][0-9]{0,2}[.,][0-9]{3}", value):
        return None
    try:
        decimal = Decimal(value.replace(",", "."))
    except InvalidOperation:
        return None
    if not decimal.is_finite() or decimal <= 0:
        return None
    return Fraction(decimal)


def _canonical_quantity(amount: str, unit: str, count: str = "1") -> tuple[Fraction, str, int] | None:
    quantity = _fraction(amount)
    if quantity is None:
        return None
    package_count = int(count)
    lowered = unit.casefold()
    if lowered == "kg":
        quantity *= 1_000
        canonical_unit = "g"
    elif lowered == "g":
        canonical_unit = "g"
    elif lowered == "l":
        quantity *= 1_000
        canonical_unit = "ml"
    elif lowered == "ml":
        canonical_unit = "ml"
    elif lowered == "stk":
        canonical_unit = "count"
    else:
        return None
    quantity *= package_count
    if quantity <= 0 or quantity.numerator > 10**12 or quantity.denominator > 10**9:
        return None
    return quantity, canonical_unit, package_count


def _strict_package(value: str) -> tuple[Fraction, str, int] | None:
    for pattern in (_PACKAGE_BEFORE_COUNT, _PACKAGE_AFTER_COUNT):
        match = pattern.fullmatch(value)
        if match is not None:
            return _canonical_quantity(match["amount"], match["unit"], match["count"])
    single = _PACKAGE_SINGLE.fullmatch(value)
    if single is not None:
        return _canonical_quantity(single["amount"], single["unit"])
    return None


def _package_descriptor(text: str, *, limits: bool = False) -> bool:
    """Accept descriptive words or typed metadata, without inferring a size."""
    if (_PACKAGE_METADATA.fullmatch(text) or limits and (
            _ODA_DISCOUNT_PREFIX.fullmatch(text) or _ODA_CUSTOMER_LIMIT_PREFIX.fullmatch(text))):
        return True
    return bool(_PACKAGE_DESCRIPTION.fullmatch(text) and not _PACKAGE_QUALIFIER.search(text))


def _package_capacities(values):
    """Combine only explicit count/total-mass or matching multipack/total pairs."""
    if len(values) == 1:
        return values[0], None
    if len(values) != 2 or any(value is None for value in values):
        return None, None
    first, total = values
    if (first[1:] == ("count", 1) and first[0].denominator == 1
            and total[1] in {"g", "ml"} and total[2] == 1):
        return total, first[0].numerator
    if first[2] > 1 and total[2] == 1 and first[:2] == total[:2]:
        return first, None
    return None, None


def _oda_boil_in_bag_multipack(segments):
    """Verify the inner multipack and its independently stated total."""
    if len(segments) < 2:
        return None
    total = _PACKAGE_SINGLE.fullmatch(segments[-1])
    label = re.fullmatch(r"boil[- ]in[- ]bag(?: (.+))?", segments[-2], re.IGNORECASE | re.ASCII)
    if not total or not segments[-1].isascii() or not label:
        return None
    prefixes = segments[:-2]
    expression = label[1]
    if expression is None and prefixes:
        expression, prefixes = prefixes[-1], prefixes[:-1]
    if (not expression or not expression.replace("×", "x").isascii()
            or any(not part.isascii() or not (_ODA_DISCOUNT_PREFIX.fullmatch(part) or _ODA_CUSTOMER_LIMIT_PREFIX.fullmatch(part))
                   for part in prefixes)):
        return None
    pack = _PACKAGE_BEFORE_COUNT.fullmatch(expression)
    if not pack or int(pack["count"]) <= 1 or total["unit"].casefold() == "stk":
        return None
    inner = _canonical_quantity(pack["amount"], pack["unit"], pack["count"])
    stated = _canonical_quantity(total["amount"], total["unit"])
    return _package_capacities([inner, stated])[0]


def _described_package(text: str, provider: str):
    if provider in {"oda", "mathem"}:
        # These providers separate package sizes and descriptors with commas.
        # Commas without a following space can be decimal separators.
        segments = text.split(", ")
        if provider == "oda":
            # Keep the full subtitle here. An unverified suffix might qualify the total.
            if described := _oda_boil_in_bag_multipack(segments):
                return described, None
            # Browser cards may put inert brand metadata after the size.
            # Quantity limits and qualifiers must remain visible to validation.
            while len(segments) > 1 and _package_descriptor(segments[-1]):
                segments.pop()
            if len(segments) == 1:
                return _strict_package(segments[0]), None
        size = _strict_package(segments[-1])
        if size is None or len(segments) < 2:
            return None, None
        descriptors = segments[:-1]
        previous = _strict_package(descriptors[-1])
        if previous is not None:
            parsed, count = _package_capacities([previous, size])
            descriptors = descriptors[:-1]
        else:
            parsed, count = size, None
            # A ranged piece count never supplies exact count capacity. The
            # independently declared final mass can still be used.
            ranged = re.fullmatch(r"([1-9][0-9]{0,2})\s*[–-]\s*([1-9][0-9]{0,2})\s*stk\.\s+(.+)",
                                  descriptors[0], re.IGNORECASE)
            if ranged and size[1] == "g" and size[2] == 1 and int(ranged[1]) <= int(ranged[2]):
                descriptors[0] = ranged[3]
        if all(_package_descriptor(part, limits=provider == "oda") for part in descriptors):
            return parsed, count
        return None, None

    # MENY puts brand/variety text on either side of the size. Consume complete
    # measurement tokens, then validate every remaining character; never take
    # the first number from arbitrary prose or silently discard another size.
    matches = []
    position = 0
    while position < len(text):
        candidates = [match for pattern in (_PACKAGE_BEFORE_COUNT, _PACKAGE_AFTER_COUNT, _PACKAGE_SINGLE)
                      if (match := pattern.search(text, position)) is not None]
        if not candidates:
            break
        match = min(candidates, key=lambda item: (item.start(), -item.end()))
        matches.append(match)
        position = match.end()
    if not 1 <= len(matches) <= 2:
        return None, None
    before, after = text[:matches[0].start()].strip(), text[matches[-1].end():].strip()
    if any(part and not _package_descriptor(part) for part in (before, after)):
        return None, None
    if len(matches) == 2 and text[matches[0].end():matches[1].start()].strip() not in {"", ","}:
        return None, None
    return _package_capacities([_strict_package(match[0]) for match in matches])


def parse_package(value: Any, *, provider: str | None = None) -> dict[str, Any] | None:
    """Read explicit package measurements independently of product names."""
    text = _display_text(value, maximum=300)
    if text is None or _VARIABLE.search(text):
        return None
    if provider == "mathem":
        text = re.sub(r"\bst\b", "stk", text, flags=re.IGNORECASE)
    contained_count = None
    parsed = _strict_package(text)
    if parsed is None and provider in {"meny", "oda", "mathem"}:
        parsed, contained_count = _described_package(text, provider)
    if parsed is None:
        return None
    quantity, unit, item_count = parsed
    result = {
        "quantity": {"numerator": quantity.numerator, "denominator": quantity.denominator},
        "unit": unit,
        "item_count": item_count,
    }
    if contained_count is not None:
        result["contained_count"] = contained_count
    return result


def parse_variable_package(value: Any, *, provider: str | None = None) -> dict[str, Any] | None:
    """Read one explicitly approximate/minimum Oda package without making it exact."""
    text = _display_text(value, maximum=300)
    if text is None or provider not in {"oda", "mathem"}:
        return None
    segment = text.split(", ")[-1]
    match = _VARIABLE_PACKAGE.fullmatch(segment)
    if match is None:
        return None
    parsed = _canonical_quantity(match["amount"], match["unit"])
    if parsed is None:
        return None
    quantity, unit, item_count = parsed
    kind = match["kind"].casefold().rstrip(".")
    return {
        "quantity": {"numerator": quantity.numerator, "denominator": quantity.denominator},
        "unit": unit,
        "item_count": item_count,
        "quantity_kind": "minimum" if kind in {"minst", "minimum"} else "expected",
    }


def _unit_price(merchandise_ore: int, package: Mapping[str, Any], packages: int) -> dict[str, Any]:
    quantity = package["quantity"]
    amount = Fraction(quantity["numerator"], quantity["denominator"]) * packages
    price = Fraction(merchandise_ore, 1) / amount
    with localcontext() as context:
        context.prec = 50
        rounded = (Decimal(price.numerator) / Decimal(price.denominator)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_EVEN
        )
    return {
        "numerator": price.numerator,
        "denominator": price.denominator,
        "unit": package["unit"],
        "display_ore_per_unit": format(rounded, "f"),
    }


def _purchase_option(
    *,
    package_count: int,
    price_kind: str,
    merchandise_ore: int | None,
    from_ore: int | None,
    deposit_ore: int | None,
    deposit_known: bool,
    offer_kind: str,
    eligibility: str,
    package: Mapping[str, Any] | None,
) -> dict[str, Any]:
    option: dict[str, Any] = {
        "package_count": package_count,
        "price_kind": price_kind,
        "offer_kind": offer_kind,
        "eligibility": eligibility,
    }
    if price_kind == "exact" and merchandise_ore is not None:
        option["merchandise_ore"] = merchandise_ore
    elif price_kind == "estimate" and merchandise_ore is not None:
        option["estimated_merchandise_ore"] = merchandise_ore
    elif price_kind == "from" and from_ore is not None:
        option["from_ore"] = from_ore
    if deposit_known and deposit_ore is not None:
        option["mandatory_deposit_ore"] = deposit_ore
    if (
        price_kind == "exact" and merchandise_ore is not None
        and eligibility == "confirmed" and package is not None
    ):
        option["comparable_merchandise_unit_price"] = _unit_price(
            merchandise_ore, package, package_count
        )
    if (
        price_kind == "exact" and merchandise_ore is not None
        and eligibility == "confirmed" and deposit_known and deposit_ore is not None
    ):
        option["total_payable_ore"] = merchandise_ore + deposit_ore
    return option


class MenyProductPriceError(HouseholdError):
    """One identified product lacks consistent payable-price evidence."""


def _normalize_meny_product(raw: Any, observed_at: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HouseholdError("MENY product result is invalid")
    product_ref = _bounded_text(raw.get("product_id"), required=True, maximum=500)
    if not product_ref or not product_ref.startswith("/varer/"):
        raise HouseholdError("MENY product result id is invalid")
    name = _bounded_text(raw.get("name"), required=True, maximum=300)
    package_text = _display_text(raw.get("package"), maximum=300)
    price_text = _display_text(raw.get("price"), maximum=100)
    campaign_tag = _display_text(raw.get("campaign_tag"), maximum=100)
    campaign = _display_text(raw.get("campaign") or raw.get("offer"), maximum=500)
    deposit_text = _display_text(raw.get("deposit"), maximum=100)
    original_price_text = _display_text(
        raw.get("original_price") or raw.get("price_compare"), maximum=100
    )
    detail_price_text = _display_text(raw.get("detail_price"), maximum=100)
    detail_original_text = _display_text(raw.get("detail_original_price"), maximum=100)
    detail_deposit_text = _display_text(raw.get("detail_deposit"), maximum=100)
    available = raw.get("available")
    availability = "available" if available is True else "unavailable" if available is False else "unknown"
    package = parse_package(package_text, provider="meny")
    exact_ore = _meny_ore(price_text)
    from_ore = _meny_pattern_ore(price_text, _MENY_FROM_MONEY)
    variable_price = bool(
        package is not None and package.get("quantity_kind") in {"minimum", "expected"}
        or package_text and _VARIABLE.search(package_text)
    ) and not (package is not None and package["unit"] == "count")
    if exact_ore is not None and not variable_price:
        price_kind = "exact"
    elif from_ore is not None:
        price_kind = "from"
    else:
        price_kind = "unavailable"
    detail_ore, detail_has_deposit, detail_is_discount = _meny_detail_price(
        detail_price_text, package
    )
    deposit_status = raw.get("deposit_status")
    detail_matches = exact_ore is not None and detail_ore == exact_ore
    deposit_known = (
        deposit_status == "none" and detail_matches
        and not detail_has_deposit and deposit_text is None and detail_deposit_text is None
    )
    deposit_ore = 0 if deposit_known else None
    deposit_present_unknown = (
        deposit_status == "present_unknown" and detail_matches
        and detail_has_deposit and detail_deposit_text == "+ pant"
        and deposit_text in {None, "+ pant"}
    )
    if deposit_status not in {None, "none", "present_unknown"}:
        raise HouseholdError("MENY product deposit evidence is invalid")
    if deposit_status is not None and not (deposit_known or deposit_present_unknown):
        raise MenyProductPriceError("MENY product deposit evidence is contradictory")
    member = _MEMBER.search(" ".join(part for part in (campaign_tag, campaign) if part)) is not None
    multi = _MULTIBUY.fullmatch(campaign_tag or "")
    multi_campaign = _MENY_MULTI_CAMPAIGN.fullmatch(campaign or "")
    confirmed_multi = (
        multi is not None
        and multi_campaign is not None
        and package is not None
        and package["item_count"] == int(multi_campaign["count"])
        and original_price_text is None
        and detail_original_text is None
        and detail_matches
        and not detail_is_discount
        and (deposit_known or deposit_present_unknown)
    )
    original_ore = _meny_pattern_ore(original_price_text, _MENY_ORIGINAL_MONEY)
    detail_original_ore = _meny_pattern_ore(
        detail_original_text, _MENY_DETAIL_ORIGINAL_MONEY
    )
    confirmed_discount = (
        exact_ore is not None and original_ore is not None and original_ore > exact_ore
        and detail_matches and detail_original_ore == original_ore
        and detail_is_discount
        and (campaign_tag or "").casefold() == "tilbud"
        and (campaign or "").casefold() == "del av kampanje: tilbud"
    )
    options = []
    if confirmed_multi and int(multi["pay"]) < int(multi["take"]) and exact_ore is not None:
        options.append(_purchase_option(
            package_count=1, price_kind=price_kind, merchandise_ore=exact_ore,
            from_ore=from_ore, deposit_ore=deposit_ore, deposit_known=deposit_known,
            offer_kind="regular", eligibility="confirmed", package=package,
        ))
        take = int(multi["take"])
        options.append(_purchase_option(
            package_count=take, price_kind=price_kind,
            merchandise_ore=exact_ore * int(multi["pay"]), from_ore=None,
            deposit_ore=(deposit_ore * take if deposit_ore is not None else None),
            deposit_known=deposit_known, offer_kind="multi_buy",
            eligibility="unknown" if member else "confirmed", package=package,
        ))
    else:
        has_unconfirmed_promotion = bool(
            raw.get("campaign_tag") or campaign or original_price_text or detail_is_discount
        )
        offer_kind = "discount" if confirmed_discount else "member" if member else "regular"
        eligibility = "confirmed" if confirmed_discount or not has_unconfirmed_promotion else "unknown"
        options.append(_purchase_option(
            package_count=1, price_kind=price_kind, merchandise_ore=exact_ore,
            from_ore=from_ore, deposit_ore=deposit_ore, deposit_known=deposit_known,
            offer_kind=offer_kind, eligibility=eligibility,
            package=package,
        ))
    display = {
        key: value for key, value in {
            "package": package_text,
            "price": price_text,
            "unit_price": _display_text(raw.get("unit_price"), maximum=100),
            "original_price": original_price_text,
            "campaign_tag": campaign_tag,
            "campaign": campaign,
            "deposit": deposit_text,
            "detail_deposit": detail_deposit_text,
        }.items() if value is not None
    }
    result: dict[str, Any] = {
        "provider": "meny", "product_ref": product_ref, "product_id": product_ref,
        "name": name, "availability": availability, "observed_at": observed_at,
        "purchase_options": options, "display": display,
    }
    from dietary_assessment import observation
    result["dietary_evidence"] = observation(raw)
    if package is not None:
        result["package"] = package
    return result


def _retail_items(value: Mapping[str, Any], *, provider: str, requested_size: int | None,
                  hosted: bool) -> tuple[str, list[Any], bool]:
    batches = value.get("result")
    if not isinstance(batches, list) or len(batches) != 1 or not isinstance(batches[0], Mapping):
        raise HouseholdError("Product search result changed")
    batch = batches[0]
    # Cap the original rows before copying or normalizing nested fields.
    limit = MAX_PRODUCTS if hosted or requested_size is None else requested_size
    if provider == "oda" and requested_size is not None:
        limit = oda_responses.search_limit(batch, limit)
    raw = batch.get("products")
    if isinstance(raw, list) and len(raw) > limit:
        if hosted:
            raise HouseholdError(f"Oda returned more than {limit} products for one query. Retry with a fresh, complete app reply.")
        raise HouseholdError("Product search returned too many products")
    if provider == "oda":
        batch = oda_responses.fields(value)["result"][0]
    query = _bounded_text(batch.get("query"), required=True, maximum=200)
    products = batch.get("products")
    has_more = batch.get("hasMore")
    if not isinstance(products, list) or not isinstance(has_more, bool):
        raise HouseholdError("Product search result changed")
    return query, products, has_more


def _normalize_retail_product(raw: Any, observed_at: str, *, provider: str = "oda") -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HouseholdError("Product result is invalid")
    product_id = raw.get("id")
    if isinstance(product_id, bool) or not isinstance(product_id, int):
        raise HouseholdError("Product result id is invalid")
    product_ref_text = str(product_id)
    if not re.fullmatch(r"[1-9]\d{0,19}", product_ref_text):
        raise HouseholdError("Product result id is invalid")
    name = _bounded_text(raw.get("name"), required=True, maximum=300)
    package_text = _display_text(raw.get("description"), maximum=300)
    package = parse_package(package_text, provider=provider)
    if package is None:
        package = parse_variable_package(package_text, provider=provider)
    availability_value = raw.get("availability")
    if isinstance(availability_value, Mapping):
        is_available = availability_value.get("isAvailable")
    else:
        is_available = availability_value
    availability = "available" if is_available is True else "unavailable" if is_available is False else "unknown"
    price_value = raw.get("price")
    exact_ore = _mathem_ore(price_value) if provider == "mathem" else _oda_ore(price_value)
    variable_price = bool(
        package is not None and package.get("quantity_kind") in {"minimum", "expected"}
        or package_text and _VARIABLE.search(package_text)
    ) and not (package is not None and package["unit"] == "count")
    if exact_ore is not None and not variable_price:
        price_kind = "exact"
    elif exact_ore is not None and package is not None and package.get("quantity_kind") in {"minimum", "expected"}:
        price_kind = "estimate"
    else:
        price_kind = "unavailable"
    option = _purchase_option(
        package_count=1, price_kind=price_kind, merchandise_ore=exact_ore,
        from_ore=None, deposit_ore=None, deposit_known=False,
        offer_kind="regular", eligibility="confirmed", package=package,
    )
    display = {
        key: value for key, value in {
            "package": package_text,
            "price": _display_text(price_value, maximum=100),
            "unit_price": _display_text(raw.get("unitPrice"), maximum=100),
            "unit_name": _display_text(raw.get("unitName"), maximum=100),
            "brand": _display_text(raw.get("brand"), maximum=200),
            "availability": _display_text(
                availability_value.get("description")
                if isinstance(availability_value, Mapping) else None,
                maximum=300,
            ),
        }.items() if value is not None
    }
    result: dict[str, Any] = {
        "provider": provider, "product_ref": product_id, "product_id": product_id,
        "name": name, "availability": availability, "observed_at": observed_at,
        "purchase_options": [option], "display": display,
    }
    from dietary_assessment import observation
    result["dietary_evidence"] = observation(raw)
    if package is not None:
        result["package"] = package
    if provider == "oda" and package_text:
        limits = []
        for segment in package_text.split(", "):
            for pattern, kind in ((_ODA_DISCOUNT_PREFIX, "discount_price"), (_ODA_CUSTOMER_LIMIT_PREFIX, "per_customer")):
                match = pattern.fullmatch(segment)
                if match:
                    limits.append({"count": int(match["count"]), "kind": kind})
        if limits:
            result["package_limit"] = min(limits, key=lambda limit: limit["count"])
    return result


def _deduplicate(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_ref: dict[Hashable, dict[str, Any]] = {}
    ordered = []
    for product in products:
        previous = by_ref.get(product["product_ref"])
        if previous is not None and previous != product:
            raise HouseholdError("provider returned conflicting duplicate product ids")
        if previous is None:
            ordered.append(product)
        by_ref[product["product_ref"]] = product
    return ordered


def normalize_meny_product_search(
    value: Any, *, observed_at: str | None = None,
    read_price_details: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not isinstance(value.get("products"), list):
        raise HouseholdError("MENY product search result changed")
    timestamp = _observed_at(observed_at)
    products = value["products"]
    if len(products) > MAX_PRODUCTS:
        raise HouseholdError("MENY product search returned too many products")
    rows = []
    price_errors = []
    for product in products:
        try:
            if (read_price_details is not None and isinstance(product, Mapping)
                    and product.get("available") is True and _meny_ore(product.get("price")) is not None):
                product = {**product, **read_price_details(product)}
            rows.append(_normalize_meny_product(product, timestamp))
        except MenyProductPriceError as exc:
            if read_price_details is None:
                raise
            price_errors.append(exc)
    if price_errors and not rows:
        raise price_errors[0]
    normalized = _deduplicate(rows)
    result = {
        "provider": "meny",
        "query": _bounded_text(value.get("query"), required=True, maximum=200),
        "observed_at": timestamp,
        "scope": {"kind": "provider_search", "page": 1, "requested_size": len(products), "returned": len(normalized), "semantics": "bounded_relevance_ranked"},
        "products": normalized,
    }
    if price_errors:
        result["excluded_candidate_count"] = len(price_errors)
        result["excluded_candidate_reason"] = "price_evidence_unavailable"
    return result


def normalize_retail_product_search(value: Any, *, observed_at: str | None = None, provider: str = "oda",
                                    requested_size: int | None = None,
                                    inspect_hosted_page: Callable | None = None) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise HouseholdError("Product search result changed")
    if requested_size is not None and (type(requested_size) is not int or not 1 <= requested_size <= MAX_PRODUCTS):
        raise HouseholdError("Product search size is invalid")
    timestamp = _observed_at(observed_at)
    query, products, has_more = _retail_items(value, provider=provider, requested_size=requested_size,
                                            hosted=inspect_hosted_page is not None)
    normalized = _deduplicate([_normalize_retail_product(product, timestamp, provider=provider) for product in products])
    if inspect_hosted_page:
        inspect_hosted_page(normalized)
    size = len(products) if requested_size is None else requested_size
    truncated = len(products) > size
    if truncated:
        # Validate every row first. Duplicate IDs occupy their original positions.
        window = {product["id"] for product in products[:size]}
        normalized = [product for product in normalized if product["product_id"] in window]
    scope = {"kind": "provider_search", "page": 1, "requested_size": size, "returned": len(normalized),
             "has_more": has_more or truncated, "semantics": "bounded_relevance_ranked"}
    if truncated or inspect_hosted_page:
        scope.update(provider_returned=len(products), provider_has_more=has_more, truncated=truncated)
    return {
        "provider": provider, "query": query, "observed_at": timestamp,
        "scope": scope,
        "products": normalized,
    }


class IncompleteProductBatch(HouseholdError):
    """Individual query results failed validation within a verified batch."""

    def __init__(self, message, observations):
        super().__init__(message)
        self.observations = observations


def validated_retail_product_batches(value: Any, queries: list[str], *, size: int) -> list[Mapping[str, Any]]:
    """Bind every native result to exactly one requested query; never zip by order."""
    if (not isinstance(queries, list) or not 1 <= len(queries) <= 8
            or any(not isinstance(query, str) or not query.strip() or len(query) > 200 for query in queries)
            or len(set(queries)) != len(queries) or type(size) is not int or not 1 <= size <= MAX_PRODUCTS):
        raise HouseholdError("Product search batch requires one to eight distinct bounded queries")
    batches = value.get("result") if isinstance(value, Mapping) else None
    if not isinstance(batches, list) or len(batches) != len(queries):
        raise HouseholdError("Product search batch scope changed")
    seen = set()
    for batch in batches:
        query = batch.get("query") if isinstance(batch, Mapping) else None
        if not isinstance(query, str) or query not in queries or query in seen:
            raise HouseholdError("Product search batch query changed")
        seen.add(query)
    return batches


def normalize_retail_product_search_batch(value: Any, queries: list[str], *, size: int,
                                          provider: str = "oda", observed_at: str | None = None) -> dict[str, dict[str, Any]]:
    batches = validated_retail_product_batches(value, queries, size=size)
    observed = {}
    failure = None
    for batch in batches:
        query = batch["query"]
        try:
            observed[query] = normalize_retail_product_search({"result": [batch]}, provider=provider,
                                                              observed_at=observed_at, requested_size=size)
        except HouseholdError as exc:
            failure = exc
    if failure:
        raise IncompleteProductBatch(str(failure), observed)
    return observed


def compare_unit_prices(left: Mapping[str, Any], right: Mapping[str, Any]) -> int:
    """Compare exact unit-price fractions without float arithmetic."""

    if left.get("unit") != right.get("unit"):
        raise HouseholdError("unit prices use incompatible dimensions")
    values = []
    for item in (left, right):
        numerator = item.get("numerator")
        denominator = item.get("denominator")
        if (
            isinstance(numerator, bool) or not isinstance(numerator, int) or numerator < 0
            or isinstance(denominator, bool) or not isinstance(denominator, int) or denominator < 1
        ):
            raise HouseholdError("unit price fraction is invalid")
        values.append((numerator, denominator))
    difference = values[0][0] * values[1][1] - values[1][0] * values[0][1]
    return -1 if difference < 0 else 1 if difference > 0 else 0

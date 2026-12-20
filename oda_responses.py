"""Oda structured replies shared by the managed client, Dots and Duet.

Only apply these conversions to retailer results. Host envelopes, browser
observations, request arguments and approval records have their own schemas.
"""
import re
from typing import Any

from core import HouseholdError


# Oda MCP 2.7 emits the manifest names. Map only known response fields back
# to the names used by the existing validators. Request fields, dietary
# evidence (e.g. may_contain) and opaque identifiers keep their spelling.
_ODA_RESPONSE_FIELDS = {
    re.sub(r"[A-Z]", lambda match: "_" + match[0].lower(), field): field
    for field in (
        "hasMore", "unitPrice", "unitName", "brandId", "thumbnailUrl", "previouslyBought", "isAvailable",
        "productQuantityCount", "totalGrossAmount", "totalBreakdown", "productDiscounts", "couponDiscount",
        "bottleDeposit", "deliveryFee", "surchargeThresholdDescription", "validationMessages", "groupType",
        "cartId", "deliverySlotId", "deliveryAddressId", "modificationDeadline", "orderStatus", "paymentStatus",
        "deliverySlot", "deliveryAddress", "isUnattendedDelivery", "deliveryDate", "isSelected", "isPrimary",
        "openDatetime", "closeDatetime", "isFull", "isUnavailable", "unavailableDescription", "cutoffTime",
        "expireAt", "orderNumber", "grossAmount", "deliverySlotDisplay", "deliveryProgress",
        "stopsBefore", "deliveriesCount", "difficultyString", "imageUrl", "isLikedByUser", "likeCount",
        "providerName", "isError",
    )
}
# The existing order view uses this spelling for tracking.
_ODA_RESPONSE_FIELDS["deliveryWindow"] = "delivery_window"


MAX_SEARCH_ROWS = 40


def search_limit(page, legacy_limit):
    """Oda 2.7 can return extra rows even for a full page."""
    return MAX_SEARCH_ROWS if "has_more" in page else legacy_limit


def reports_error(value):
    return isinstance(value, dict) and ("error" in value or value.get("isError", False) is not False
                                        or value.get("is_error", False) is not False)


class ResponseError(HouseholdError):
    """A failed provider reply or conflicting field names."""


def fields(value: Any, *, reject_purchase_markers=False) -> Any:
    if isinstance(value, list):
        return [fields(item, reject_purchase_markers=reject_purchase_markers) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        field = _ODA_RESPONSE_FIELDS.get(key, key)
        if field in result:
            raise ResponseError("Oda returned ambiguous field aliases")
        if reject_purchase_markers and field == "previouslyBought":
            raise ResponseError("Unexpected purchase marker in a non-product observation")
        result[field] = fields(item, reject_purchase_markers=reject_purchase_markers)
    if reports_error(result):
        raise ResponseError("Oda returned an unsuccessful structured result")
    # Cart and order replies may be journaled. Keep account purchase markers
    # out of all regular responses, including product planning observations.
    result.pop("previouslyBought", None)
    return result


def without_purchase_markers(value):
    """Keep the exact reply spelling for replay checks, excluding account history."""
    if isinstance(value, list):
        return [without_purchase_markers(item) for item in value]
    if isinstance(value, dict):
        return {key: without_purchase_markers(item) for key, item in value.items()
                if key not in ("previously_bought", "previouslyBought")}
    return value


def show_previous_purchases(products, rows):
    """Annotate only the verified catalog window. Conflicting history is unknown."""
    markers = {}
    for row in rows:
        product_id = row["id"]
        flag = row.get("previously_bought", row.get("previouslyBought"))
        if type(flag) is not bool or markers.setdefault(product_id, flag) is not flag:
            markers[product_id] = None
    for product in products:
        flag = markers[product["product_id"]]
        if flag is not None:
            product["previously_bought"] = flag

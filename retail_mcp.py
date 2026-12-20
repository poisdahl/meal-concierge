"""Shared Oda/Mathem MCP transport, not an adapter for arbitrary stores.

Live initialize/tools-list establishes the available operations. The observed
Oda schema has provider-specific Mathem adaptations verified against selected
authenticated product/cart/delivery/order responses and synthetic tests. Endpoints, OAuth
registrations, prices and cart displays remain provider-specific.
"""

from __future__ import annotations

import asyncio
import argparse
from contextlib import contextmanager
from copy import deepcopy
from threading import Lock
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from core import HouseholdError, cart_contents, cart_summary, validate_delivery_slot
from product_observations import _mathem_ore, normalize_retail_product_search, normalize_retail_product_search_batch


class RetailPreDispatchError(HouseholdError):
    """A local stop before entering the retailer transport for this call."""


ODA_ENDPOINT = "https://oda.com/mcp"
SERVER_NAME = "oda-weekly"
MATHEM_ENDPOINT = "https://www.mathem.se/mcp"
REQUIRED_TOOLS = frozenset({
    "product_search", "recipe_search", "likely_to_buy", "get_cart",
    "manipulate_cart", "get_delivery_addresses", "get_delivery_slots",
    "select_delivery_slot", "get_orders", "get_order", "order_tracking",
})

# Oda MCP 2.7 emits the manifest names. Map only known response fields back
# to the names used by the existing validators. Request fields, dietary
# evidence (e.g. may_contain) and opaque identifiers keep their spelling.
_ODA_RESPONSE_FIELDS = {
    re.sub(r"[A-Z]", lambda match: "_" + match[0].lower(), field): field
    for field in (
        "hasMore", "unitPrice", "unitName", "brandId", "thumbnailUrl", "previouslyBought", "isAvailable",
        "productQuantityCount", "totalGrossAmount", "totalBreakdown", "productDiscounts", "couponDiscount",
        "bottleDeposit", "deliveryFee", "surchargeThresholdDescription", "validationMessages", "groupType",
        "deliverySlot", "deliveryAddress", "isUnattendedDelivery", "deliveryDate", "isSelected", "isPrimary",
        "openDatetime", "closeDatetime", "isFull", "isUnavailable", "unavailableDescription", "cutoffTime",
        "expireAt", "orderNumber", "grossAmount", "deliverySlotDisplay", "deliveryProgress",
        "stopsBefore", "deliveriesCount", "difficultyString", "imageUrl", "isLikedByUser", "likeCount",
        "providerName", "isError",
    )
}
# The existing order view uses this spelling for tracking.
_ODA_RESPONSE_FIELDS["deliveryWindow"] = "delivery_window"


def _oda_response_fields(value: Any) -> Any:
    if isinstance(value, list):
        return [_oda_response_fields(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        field = _ODA_RESPONSE_FIELDS.get(key, key)
        if field in result:
            raise HouseholdError("Oda returned ambiguous field aliases")
        result[field] = _oda_response_fields(item)
    if result.get("isError", False) is not False or "error" in result:
        raise HouseholdError("Oda returned an unsuccessful structured result")
    # Cart and order replies may be journaled. Keep account purchase markers
    # out of all regular responses, including product planning observations.
    result.pop("previouslyBought", None)
    return result


def _show_previous_purchases(products, rows):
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


def _product_page(value, *, provider, requested_size, observed_at=None):
    # Decide per query so a malformed sibling cannot discard a valid page.
    pages = value.get("result")
    extra = (provider == "oda" and isinstance(pages, list) and len(pages) == 1
             and isinstance(pages[0], dict) and "has_more" in pages[0])
    return normalize_retail_product_search(
        _oda_response_fields(value) if provider == "oda" else value, provider=provider,
        observed_at=observed_at, requested_size=requested_size, allow_extra=extra,
    )


RETAIL_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})"
)
ODA_EXACT_PRICE = re.compile(r"kr\u00a0(0|[1-9]\d{0,6})")
ODA_FROM_PRICE = re.compile(r"[Ff]ra[ \u00a0]kr[ \u00a0](0|[1-9]\d{0,6})")
ODA_SLOT_REF = re.compile(r"oda:(\d{4}-\d{2}-\d{2}):(0|[1-9]\d*)")
ODA_CART_DELIVERY = re.compile(
    r"Hjemlevering mellom kl (?P<start>[01]\d|2[0-3]) og (?P<end>[01]\d|2[0-3]), "
    r"(?:(?P<relative>i dag|i morgen)|"
    r"(?P<day>0?[1-9]|[12]\d|3[01])\. (?P<month>jan|feb|mar|apr|mai|jun|jul|aug|sep|okt|nov|des))"
)
ODA_MONTHS = {
    name: index for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "des"),
        start=1,
    )
}


def _retail_timestamp(value: Any) -> tuple[str, datetime]:
    if not isinstance(value, str) or len(value) > 64 or RETAIL_TIMESTAMP.fullmatch(value) is None:
        raise HouseholdError("Delivery slot timestamp changed")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HouseholdError("Delivery slot timestamp changed") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HouseholdError("Delivery slot timestamp changed")
    return value, parsed


def _oda_price(value: Any) -> tuple[int | None, str]:
    if not isinstance(value, str) or len(value) > 64:
        return None, "unavailable"
    match = ODA_EXACT_PRICE.fullmatch(value)
    if match:
        return int(match[1]) * 100, "exact"
    lower = ODA_FROM_PRICE.fullmatch(value)
    if lower:
        return int(lower[1]) * 100, "from"
    return None, "unavailable"


def retail_delivery_slot_date(value: Any, *, provider: str = "oda") -> str:
    pattern = ODA_SLOT_REF if provider == "oda" else re.compile(r"mathem:(\d{4}-\d{2}-\d{2}):(0|[1-9]\d*)")
    match = pattern.fullmatch(str(value or ""))
    if match is None:
        raise HouseholdError("Delivery slot_ref is invalid")
    try:
        return date.fromisoformat(match[1]).isoformat()
    except ValueError as exc:
        raise HouseholdError("Delivery slot_ref is invalid") from exc


def oda_cart_delivery_window(value: Any, *, today: date | None = None, allow_unknown_slot_id: bool = False) -> dict[str, Any]:
    """Parse the exact selected-delivery display observed in an Oda cart."""

    if not isinstance(value, Mapping):
        raise HouseholdError("Oda selected cart delivery changed")
    slot_id = value.get("slot_id")
    display = value.get("display")
    if not (allow_unknown_slot_id and slot_id is None) and (
            isinstance(slot_id, bool) or not isinstance(slot_id, int) or slot_id < 0):
        raise HouseholdError("Oda selected cart delivery changed")
    if not isinstance(display, str) or len(display.encode("utf-8")) > 200:
        raise HouseholdError("Oda selected cart delivery changed")
    match = ODA_CART_DELIVERY.fullmatch(display)
    if match is None:
        raise HouseholdError("Oda selected cart delivery changed")
    current = today or datetime.now(ZoneInfo("Europe/Oslo")).date()
    if match["relative"] is not None:
        delivery_date = current + timedelta(days=0 if match["relative"] == "i dag" else 1)
    else:
        month = ODA_MONTHS[match["month"]]
        day = int(match["day"])
        year = current.year + (1 if (month, day) < (current.month, current.day) else 0)
        try:
            delivery_date = date(year, month, day)
        except ValueError as exc:
            raise HouseholdError("Oda selected cart delivery changed") from exc
    return {
        "slot_id": slot_id,
        "date": delivery_date.isoformat(),
        "start": f"{int(match['start']):02d}:00",
        "end": f"{int(match['end']):02d}:00",
    }


def retail_cart_delivery_matches_slot(
    cart_delivery: Any,
    slot_value: Any,
    *,
    today: date | None = None,
    provider: str = "oda",
) -> bool:
    """Bind the selected cart to a slot using each supported store's contract."""

    slot = validate_delivery_slot(slot_value)
    if provider == "mathem":
        return (
            isinstance(cart_delivery, Mapping)
            and type(cart_delivery.get("slot_id")) is int
            and cart_delivery["slot_id"] == slot["provider_slot_id"]
        )
    start = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")).astimezone(
        ZoneInfo("Europe/Oslo")
    )
    end = datetime.fromisoformat(slot["end_at"].replace("Z", "+00:00")).astimezone(
        ZoneInfo("Europe/Oslo")
    )
    cart_today = today
    if cart_today is None:
        display = cart_delivery.get("display") if isinstance(cart_delivery, Mapping) else None
        parsed_display = ODA_CART_DELIVERY.fullmatch(display) if isinstance(display, str) else None
        cart_today = (
            datetime.now(ZoneInfo("Europe/Oslo")).date()
            if parsed_display is not None and parsed_display["relative"] is not None
            else start.date()
        )
    cart_window = oda_cart_delivery_window(cart_delivery, today=cart_today)
    return (
        cart_window["slot_id"] == slot["provider_slot_id"]
        and cart_window["date"] == start.date().isoformat()
        and cart_window["start"] == start.strftime("%H:%M")
        and cart_window["end"] == end.strftime("%H:%M")
    )


def normalize_retail_delivery_slot(value: Any, *, provider: str = "oda") -> dict[str, Any]:
    """Normalize the shared Oda/Mathem slot fields with provider-specific prices."""

    required = {
        "id", "openDatetime", "closeDatetime", "price",
        "isSelected", "isFull", "isUnavailable",
    }
    if not isinstance(value, Mapping) or not required.issubset(value):
        raise HouseholdError("Delivery slot changed")
    provider_id = value.get("id")
    if isinstance(provider_id, bool) or not isinstance(provider_id, int) or provider_id < 0:
        raise HouseholdError("Delivery slot id changed")
    if not all(isinstance(value.get(field), bool) for field in ("isSelected", "isFull", "isUnavailable")):
        raise HouseholdError("Delivery slot availability changed")
    start_at, start = _retail_timestamp(value.get("openDatetime"))
    end_at, end = _retail_timestamp(value.get("closeDatetime"))
    if end <= start:
        raise HouseholdError("Delivery slot must end after it starts")
    price_ore, price_kind = _oda_price(value.get("price"))
    if provider == "mathem":
        price_ore = _mathem_ore(value.get("price"))
        price_kind = "exact" if price_ore is not None else "unavailable"
    delivery_date = start.astimezone(ZoneInfo("Europe/Stockholm" if provider == "mathem" else "Europe/Oslo")).date().isoformat()
    return validate_delivery_slot({
        "slot_ref": f"{provider}:{delivery_date}:{provider_id}",
        "provider_slot_id": provider_id,
        "start_at": start_at,
        "end_at": end_at,
        "price_ore": price_ore,
        "price_kind": price_kind,
        "selected": value["isSelected"],
    })


def normalize_retail_delivery_slots(value: Any, *, provider: str = "oda", include_cutoffs: bool = False) -> dict[str, Any]:
    """Return selectable slots from the shared Oda/Mathem delivery-date response."""

    if not isinstance(value, Mapping) or set(value) != {"deliveryDate", "slots"}:
        raise HouseholdError("Delivery slots changed")
    try:
        delivery_date = date.fromisoformat(str(value.get("deliveryDate") or ""))
    except ValueError as exc:
        raise HouseholdError("Delivery date changed") from exc
    raw_slots = value.get("slots")
    if not isinstance(raw_slots, list):
        raise HouseholdError("Delivery slots changed")
    slots, cutoffs = [], {}
    for raw in raw_slots:
        if not isinstance(raw, Mapping):
            raise HouseholdError("Delivery slot changed")
        if not all(isinstance(raw.get(field), bool) for field in ("isSelected", "isFull", "isUnavailable")):
            raise HouseholdError("Delivery slot availability changed")
        if raw["isFull"] or raw["isUnavailable"]:
            continue
        slot = normalize_retail_delivery_slot(raw, provider=provider)
        start = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00"))
        if start.astimezone(ZoneInfo("Europe/Stockholm" if provider == "mathem" else "Europe/Oslo")).date() != delivery_date:
            raise HouseholdError("Delivery slot date changed")
        slots.append(slot)
        if include_cutoffs and raw.get("cutoffTime") is not None:
            ref, cutoff = slot["slot_ref"], raw["cutoffTime"]
            cutoffs[ref] = cutoff if cutoffs.get(ref, cutoff) == cutoff else False
    references: dict[str, dict[str, Any]] = {}
    for slot in slots:
        previous = references.get(slot["slot_ref"])
        if previous is not None and previous != slot:
            raise HouseholdError("Provider returned conflicting delivery slot ids")
        references[slot["slot_ref"]] = slot
    if sum(slot["selected"] for slot in references.values()) > 1:
        raise HouseholdError("Selected delivery slot is ambiguous")
    return {
        "provider": provider,
        "delivery_date": delivery_date.isoformat(),
        **({"booking_cutoffs": cutoffs} if include_cutoffs else {}),
        "availability": {"date": delivery_date.isoformat(), "total": len(raw_slots), "selectable": len(references),
                         "full": sum(row["isFull"] for row in raw_slots),
                         "unavailable": sum(row["isUnavailable"] for row in raw_slots)},
        "slots": list(references.values()),
    }


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return _json_value(dump(mode="json", by_alias=True, exclude_none=True))
    raise HouseholdError("MCP returned an unsupported value")


class RetailMcpClient:
    def product_dietary_evidence(self, reference, *, deadline=None):
        from dietary_assessment import read_retail_product_evidence
        key = (self.provider, str(reference))
        with self._detail_cache_lock:
            retained = self._detail_cache.get(key)
            if retained is not None and not 0 <= time.monotonic() - retained[0] <= 300:
                retained = None
                self._detail_cache.pop(key, None)
        validator = {"if_none_match": retained[1]} if retained else {}
        result = read_retail_product_evidence(reference, deadline, provider=self.provider,
                                              previous=retained[2] if retained else None, validator=validator)
        if result.get("unavailable") or not validator.get("etag"):
            with self._detail_cache_lock:
                if self._detail_cache.get(key) is retained:
                    self._detail_cache.pop(key, None)
        else:
            with self._detail_cache_lock:
                # Limit the per-household public facts held in memory. A lost
                # process or discarded entry only causes a fresh complete read.
                if len(self._detail_cache) >= 256 and key not in self._detail_cache:
                    self._detail_cache.pop(next(iter(self._detail_cache)))
                self._detail_cache[key] = (time.monotonic(), validator["etag"], deepcopy(result))
        return result

    def __init__(self, token_directory: Path | str, *, provider: str = "oda"):
        if provider not in {"oda", "mathem"}:
            raise HouseholdError("MCP provider must be oda or mathem")
        self.provider = provider
        self.label = "Mathem" if provider == "mathem" else "Oda"
        self.endpoint = MATHEM_ENDPOINT if provider == "mathem" else ODA_ENDPOINT
        self.server_name = "mathem-weekly" if provider == "mathem" else SERVER_NAME
        self.token_directory = Path(token_directory)
        self._detail_cache = {}
        self._detail_cache_lock = Lock()

    def probe(self) -> dict[str, Any]:
        return self._run(None, {}, 90.0)

    def product_search_batch(self, queries: list[str], *, size: int, deadline=None):
        if (not isinstance(queries, list) or not 1 <= len(queries) <= 8
                or any(not isinstance(query, str) or not query.strip() or len(query) > 200 for query in queries)
                or len(set(queries)) != len(queries)):
            raise HouseholdError("Product search batch requires one to eight distinct queries")
        # Native multi-query shape is verified for Oda. Other retailers keep
        # their supported single-query path, including Mathem translations.
        if self.provider != "oda" or len(queries) == 1:
            return {query: self.call("product_search", {"queries": [query], "page": 1, "size": size},
                                     deadline=deadline) for query in queries}
        return self.call("product_search", {"queries": queries, "page": 1, "size": size}, deadline=deadline)

    def call(self, tool: str, arguments: Mapping[str, Any], *, deadline: float | None = None,
             include_previously_bought: bool = False) -> dict[str, Any]:
        if not isinstance(tool, str) or not tool:
            raise HouseholdError(f"{self.label} tool is missing")
        timeout = 90.0 if deadline is None else deadline - time.monotonic()
        if timeout <= 0:
            raise RetailPreDispatchError(f"{self.label} operation deadline reached")
        provider_arguments = dict(arguments)
        if type(include_previously_bought) is not bool or (include_previously_bought and (
                type(self) is not RetailMcpClient or self.provider != "oda" or tool != "product_search"
                or not isinstance(arguments.get("queries"), list) or len(arguments["queries"]) != 1)):
            raise RetailPreDispatchError("Purchase markers require a single Oda catalog search")
        if self.provider == "oda" and tool in {"product_search", "recipe_search", "get_orders"} and "size" in provider_arguments:
            size = provider_arguments["size"]
            if type(size) is not int or not 1 <= size <= 20:
                raise RetailPreDispatchError("Oda page size must be an integer from 1 to 20")
        translated_query = (
            self.provider == "mathem" and tool == "product_search"
            and provider_arguments.get("queries") == ["rapsolje"]
        )
        if translated_query:
            # The Swedish catalog's oil search uses rapsolja. Keep the exact
            # ingredient identity and the actual provider search observable.
            provider_arguments["queries"] = ["rapsolja"]
        # Local display options never become retailer arguments or shared client state.
        view = {"include_previously_bought": True} if include_previously_bought else {}
        result = self._run(tool, provider_arguments, min(timeout, 90.0), **view)
        if translated_query:
            if result.get("query") != "rapsolja":
                raise HouseholdError("Mathem product search query changed")
            result["query"] = "rapsolje"
            result["scope"]["provider_query"] = "rapsolja"
        return result

    def _run(self, tool: str | None, arguments: dict[str, Any], timeout: float, **view) -> dict[str, Any]:
        if not self.token_directory.is_dir():
            raise RetailPreDispatchError(f"{self.label} login is required")
        deadline = time.monotonic() + timeout
        with self._lock(deadline=deadline):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RetailPreDispatchError(f"{self.label} operation deadline reached")
            try:
                return asyncio.run(self._run_async(tool, arguments, remaining, **view))
            except HouseholdError:
                raise
            except Exception as exc:
                # AnyIO groups transport failures; retain our actionable auth
                # status without exposing third-party response/exception text.
                errors = [exc]
                while errors:
                    error = errors.pop(0)
                    if isinstance(error, HouseholdError):
                        raise error from None
                    if isinstance(error, BaseExceptionGroup):
                        errors.extend(error.exceptions)
                raise HouseholdError(f"{self.label} MCP is unavailable") from None

    async def _run_async(self, tool: str | None, arguments: dict[str, Any], timeout: float, *, auth=None,
                         include_previously_bought: bool = False) -> dict[str, Any]:
        # Session negotiation, authentication and discovery can contact the
        # provider, but cannot dispatch the requested merchant tool. Once
        # call_tool begins, even a transport teardown failure is ambiguous.
        entered_tool = False
        try:
            try:
                import httpx2 as httpx
                from mcp import ClientSession
                from mcp.client.streamable_http import streamable_http_client
                from provider_oauth import build_auth
            except ImportError as exc:
                raise HouseholdError("Meal Concierge MCP runtime is unavailable") from exc

            provider = auth or build_auth(self.token_directory, self.server_name, self.label, self.endpoint)
            async def reject_redirect(response: Any) -> None:
                # httpx response hooks run before next_request is populated. Never
                # forward credential-bearing POST bodies to a redirect destination.
                if response.is_redirect:
                    raise HouseholdError(f"{self.label} MCP redirect is unsupported")

            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(
                    auth=provider,
                    follow_redirects=False,
                    timeout=httpx.Timeout(timeout, read=min(60.0, timeout)),
                    event_hooks={"response": [reject_redirect]},
                ) as client:
                    async with streamable_http_client(self.endpoint, http_client=client, terminate_on_close=False) as streams:
                        async with ClientSession(streams[0], streams[1], read_timeout_seconds=timeout) as session:
                            initialized = await session.initialize()
                            tools: list[Any] = []
                            cursor: str | None = None
                            for _ in range(10):
                                page = await (session.list_tools(cursor=cursor) if cursor else session.list_tools())
                                tools.extend(page.tools)
                                cursor = getattr(page, "next_cursor", getattr(page, "nextCursor", None))
                                if not cursor:
                                    break
                            names = {str(getattr(item, "name", "")) for item in tools}
                            missing = sorted(REQUIRED_TOOLS - names)
                            if missing:
                                raise HouseholdError(f"{self.label} MCP lacks required operations: " + ", ".join(missing))
                            server_info = _json_value(getattr(initialized, "server_info", None))
                            protocol = str(getattr(initialized, "protocol_version", ""))
                            status = {
                                "status": "ready",
                                "protocol_version": protocol,
                                "server": server_info,
                                "tool_count": len(names),
                                "tools": sorted(names),
                            }
                            if tool is None:
                                return status
                            if tool not in names:
                                raise HouseholdError(f"{self.label} does not expose {tool}")
                            entered_tool = True
                            result = await session.call_tool(tool, arguments)
        except Exception as exc:
            if tool == "manipulate_cart" and not entered_tool:
                raise RetailPreDispatchError(f"{self.label} cart operation stopped before tool dispatch") from exc
            raise
        if bool(getattr(result, "is_error", getattr(result, "isError", False))):
            raise HouseholdError(f"{self.label} rejected the operation")
        structured = getattr(result, "structured_content", getattr(result, "structuredContent", None))
        value = _json_value(structured)
        return self._normalize_result(tool, arguments, value, include_previously_bought=include_previously_bought)

    def _normalize_result(self, tool, arguments, value, *, include_previously_bought=False):
        if not isinstance(value, dict):
            raise HouseholdError(f"{self.label} returned no structured result")
        if self.provider == "oda" and tool != "product_search":
            value = _oda_response_fields(value)
        if tool == "manipulate_cart":
            # Both retail manifests return an updated grouped cart. A transport
            # admission or bare success flag cannot establish that ending.
            cart = value.get("result") if set(value) == {"result"} else value
            if (not isinstance(cart, dict) or not isinstance(cart.get("groups"), list)
                    or type(cart.get("productQuantityCount")) is not int
                    or not isinstance(cart.get("totalGrossAmount"), str)
                    or any(key in cart for key in ("status", "queued", "pending", "accepted", "success", "error"))):
                raise HouseholdError("retailer cart operation returned no concluded cart")
            lines = cart_contents(cart)["items"]
            if (cart["productQuantityCount"] != sum(row["quantity"] for row in lines)
                    or any(not row["product_id"].isdecimal() for row in lines)):
                raise HouseholdError("retailer cart result has inconsistent product quantities")
            return cart
        if tool == "get_delivery_slots":
            return normalize_retail_delivery_slots(value, provider=self.provider, include_cutoffs=True)
        if tool == "product_search":
            queries = arguments.get("queries")
            requested_size = arguments.get("size", 5 if self.provider == "oda" else None)
            if isinstance(queries, list) and len(queries) > 1:
                if self.provider == "oda":
                    _oda_response_fields({key: item for key, item in value.items() if key != "result"})
                return normalize_retail_product_search_batch(value, queries, size=requested_size, provider=self.provider,
                                                             normalize_page=_product_page)
            normalized = _product_page(value, provider=self.provider,
                                       requested_size=requested_size if self.provider == "oda" else None)
            if self.provider == "oda" and queries != [value["result"][0]["query"]]:
                raise HouseholdError("Product search result query changed")
            if self.provider == "oda" and include_previously_bought is True:
                _show_previous_purchases(normalized["products"], value["result"][0]["products"])
            if isinstance(requested_size, int) and not isinstance(requested_size, bool):
                normalized["scope"]["requested_size"] = requested_size
            return normalized
        return value

    @contextmanager
    def _lock(self, *, deadline=None):
        path = self.token_directory / f".{self.provider}-household.lock"
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            # Interactive login/explicit owners retain nonblocking acquisition.
            # A provider call may absorb short-lived contention within its deadline.
            until = min(deadline, time.monotonic() + 2.0) if deadline is not None else time.monotonic()
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        raise RetailPreDispatchError(f"another {self.label} operation is active") from exc
                    time.sleep(min(0.025, remaining))
                except OSError as exc:
                    raise RetailPreDispatchError(f"{self.label} operation lock unavailable") from exc
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Oda/Mathem MCP startup/preflight check")
    parser.add_argument("--provider", choices=("oda", "mathem"), default="oda")
    parser.add_argument("--tokens", type=Path, required=True)
    parser.add_argument("--state", action="store_true", help="also read a secret-free cart/order baseline")
    args = parser.parse_args()
    client = RetailMcpClient(args.tokens, provider=args.provider)
    probe = client.probe()
    output: dict[str, Any] = {
        "status": probe["status"],
        "protocol_version": probe["protocol_version"],
        "server": probe["server"],
        "tool_count": probe["tool_count"],
    }
    if args.state:
        cart = cart_summary(client.call("get_cart", {}))
        orders = client.call("get_orders", {"page": 1, "size": 20})
        encoded = json.dumps({"cart": cart, "orders": orders}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        values = orders.get("orders") if isinstance(orders.get("orders"), list) else []
        latest_status = None
        if values:
            latest = values[0]
            order_id = str(latest.get("orderNumber") or latest.get("order_number") or "") if isinstance(latest, Mapping) else ""
            if order_id:
                latest_status = client.call("order_tracking", {"order_number": order_id}).get("status")
        output["baseline"] = {
            "digest": hashlib.sha256(encoded).hexdigest(),
            "cart_lines": len(cart["items"]),
            "cart_count": cart["count"],
            "cart_total": cart["total"],
            "delivery_selected": bool((cart.get("delivery") or {}).get("display")),
            "orders_returned": len(values),
            "latest_order_status": latest_status,
        }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()

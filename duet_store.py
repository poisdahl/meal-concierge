"""Read-only Duet retailer frames and exact, owner-operated merchant handoffs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import uuid

from core import contains_line_controls
from agent_views import project_agent_result
import hosted_oda
from retail_mcp import MATHEM_ENDPOINT, ODA_ENDPOINT, normalize_retail_delivery_slots
from service_common import safe_order_id
from shopping_lists import _page, build_list


STORES = {
    "oda": {"currency": "NOK", "site": "https://oda.com/no/", "endpoint": ODA_ENDPOINT,
            "cart": "https://oda.com/no/cart/", "orders": "https://oda.com/no/account/orders/",
            "product": r"https://oda\.com/no/products/[1-9][0-9]*(?:-[A-Za-z0-9._~-]+)?/?"},
    "mathem": {"currency": "SEK", "site": "https://www.mathem.se/se/", "endpoint": MATHEM_ENDPOINT,
               "cart": "https://www.mathem.se/se/cart/", "orders": "https://www.mathem.se/se/account/orders/",
               "product": r"https://www\.mathem\.se/se/products/[1-9][0-9]*(?:-[A-Za-z0-9._~-]+)?/?"},
    "meny": {"currency": "NOK", "site": "https://meny.no/", "cart": "https://meny.no/kassen",
             "orders": "https://meny.no/trumf-profil/nettbutikk",
             "product": r"https://meny\.no/varer/(?:[A-Za-z0-9_~-]+/){0,11}[A-Za-z0-9_~-]+-[0-9]{8,14}/?"},
}
CONNECTOR_READS = {
    "catalog": {"products", "recipes"}, "cart": {"get"},
    "delivery": {"list"}, "orders": {"list", "get", "track"},
}
HANDOFFS = {"cart", "delivery", "checkout", "edit_order", "cancel_order"}
PAYMENT = {"oda": {"card", "vipps"}, "mathem": {"card"}, "meny": {"vipps"}}


def capabilities():
    return {retailer: {"site": store["site"], "currency": store["currency"],
                       "browser_reads": {"catalog": ["products"]},
                       "connector_endpoint": store.get("endpoint"),
                       "connector_reads": {op: sorted(actions) for op, actions in CONNECTOR_READS.items()}
                       if "endpoint" in store else {},
                       "owner_handoffs": sorted(HANDOFFS), "writes": False}
            for retailer, store in STORES.items()}


def clean_text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and not contains_line_controls(value)


def start(request):
    common = {"provider", "operation", "action", "transport"}
    provider = request.get("provider")
    if provider not in STORES:
        raise ValueError("Choose Oda, Mathem or MENY.")
    store = STORES[provider]
    operation, action, transport = request.get("operation"), request.get("action"), request.get("transport")
    extra = request.keys() - common
    address = None
    if transport == "browser":
        if (operation, action) != ("catalog", "products") or not {"query"} <= extra <= {"query", "limit"}:
            raise ValueError("Use the Duet cloud browser for a public product search.")
        query, limit = request["query"], request.get("limit", 5)
        if not clean_text(query, 200) or type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Use a short product search and a limit of 1 to 20.")
        tool, arguments, origin = "public_product_search", {"query": query, "limit": limit}, store["site"]
    elif transport == "connector":
        if "endpoint" not in store or action not in CONNECTOR_READS.get(operation, ()):
            raise ValueError("Choose a supported read from the official Oda or Mathem connector.")
        address = request.get("selected_address_id")
        if operation == "catalog":
            if "selected_address_id" in extra:
                raise ValueError("A catalog search does not need a delivery address.")
        elif type(address) is not int or not 0 < address < 2**53:
            raise ValueError("Confirm the selected address ID from the original retailer account first.")
        arguments = {key: request[key] for key in extra - {"selected_address_id"}}
        tool, arguments = hosted_oda.tool_request({"operation": operation, "action": action,
                                                  "response_view": "agent", **arguments})
        origin = store["endpoint"]
    else:
        raise ValueError("Select the official connector or the Duet cloud browser.")
    now = datetime.now(timezone.utc)
    return {"provider": provider, "transport": transport, "origin": origin, "tool": tool,
            "read_id": str(uuid.uuid4()), "arguments": arguments,
            "arguments_sha256": hosted_oda.arguments_digest(arguments),
            "issued_at": now.isoformat(), "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "account_check": {"tool": "get_delivery_addresses", "arguments": {},
                              "selected_address_id": address} if address is not None else None}


def connector_fields(value):
    """Accept the manifest's snake_case names and the existing wire aliases."""
    if isinstance(value, list):
        return [connector_fields(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        key = re.sub(r"_([a-z])", lambda match: match[1].upper(), key)
        if key in result:
            raise ValueError("Connector result contains ambiguous field aliases.")
        result[key] = connector_fields(item)
    if hosted_oda.reports_search_error(result):
        raise ValueError("The connector did not return a successful structured result.")
    return result


def observed_addresses(value):
    rows = connector_fields(value).get("result")
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 100
            or any(not isinstance(row, dict) or row.keys() != {"id", "isSelected"} or type(row.get("id")) is not int
                   or not 0 < row["id"] < 2**53 or type(row.get("isSelected")) is not bool for row in rows)
            or len({row["id"] for row in rows}) != len(rows)):
        raise ValueError("The connector's selected address is unverified.")
    return {row["id"]: row["isSelected"] for row in rows}


def browser_products(provider, arguments, data):
    store = STORES[provider]
    if (set(data) != {"query", "products", "currency"} or data["query"] != arguments["query"]
            or data["currency"] != store["currency"] or not isinstance(data["products"], list)
            or len(data["products"]) > arguments["limit"]):
        raise ValueError("Use the exact public query, currency and observed product pages.")
    products, seen = [], set()
    for row in data["products"]:
        if (not isinstance(row, dict) or not {"name", "url"} <= row.keys() <= {"name", "url", "package", "price_minor"}
                or not clean_text(row["name"], 300) or not clean_text(row["url"], 500)
                or not re.fullmatch(store["product"], row["url"]) or row["url"].rstrip("/") in seen
                or ("package" in row and not clean_text(row["package"], 150))
                or ("price_minor" in row and (type(row["price_minor"]) is not int or not 0 <= row["price_minor"] <= 10**9))):
            raise ValueError("A public product row is incomplete, duplicated or from another retailer.")
        seen.add(row["url"].rstrip("/"))
        products.append(row)
    return {"query": arguments["query"], "products": products, "scope": "public_product_pages"}


def connector_view(provider, tool, arguments, data, observed):
    data = connector_fields(data)
    if tool == "get_cart":
        if provider == "oda":
            if data.get("currency", "NOK") != "NOK":
                raise ValueError("Oda returned a cart outside the expected currency.")
            return hosted_oda.cart_view({key: data[key] for key in hosted_oda.CART_FIELDS if key in data})
        from dots_mathem import CART_URLS, validate_cart

        if data.get("url") not in CART_URLS:
            raise ValueError("Mathem returned a cart outside the expected shop.")
        validate_cart(data)
        view = project_agent_result("cart", "get", data, limit=20)
        if "amounts" not in view or view.get("cart_normalization"):
            raise ValueError("Mathem cart totals could not be verified.")
        if isinstance(view.get("delivery"), dict):
            view["delivery"].pop("address", None)
        return {**view, "cart_url": data["url"]}
    if tool == "product_search":
        query = arguments["queries"][0]
        return hosted_oda.product_search_views(data, arguments, observed, provider=provider,
                                               evidence="duet_host_connector")[query]
    if tool == "recipe_search":
        return hosted_oda.recipes(data, arguments, provider=provider)
    if tool == "get_delivery_slots":
        if provider == "oda":
            return hosted_oda.delivery_view(data, arguments)
        if (not isinstance(data.get("slots"), list) or len(data["slots"]) > 400
                or ("delivery_date" in arguments and data.get("deliveryDate") != arguments["delivery_date"])):
            raise ValueError("Mathem delivery did not match the requested date.")
        return normalize_retail_delivery_slots(data, provider="mathem")
    return hosted_oda.orders_view(tool, data, arguments, provider=provider)


def complete(frame, reply):
    fixed = {key: frame[key] for key in ("read_id", "provider", "tool", "transport", "origin", "arguments_sha256")}
    if any(reply.get(key) != value for key, value in fixed.items()):
        raise ValueError("The observation does not match the original Duet read frame.")
    now = datetime.now(timezone.utc)
    observed = hosted_oda.response_time(reply.get("observed_at"))
    if not hosted_oda.response_time(frame["issued_at"]) <= observed <= now < hosted_oda.response_time(frame["expires_at"]):
        raise ValueError("The original read expired or its observation time is invalid. Use a new request for a fresh read.")
    common = fixed.keys() | {"observed_at"}
    if reply.keys() == common | {"unavailable"} and reply["unavailable"] is True:
        return {"ok": False, "status": "store_read_unavailable", "provider": frame["provider"],
                "next": "Check the official connector or use the retailer's public pages in Duet's cloud browser."}
    required = common | {"arguments", "result"} | ({"account_before", "account_after"} if frame["account_check"] else set())
    if (reply.keys() != required or not isinstance(reply["result"], dict)
            or not isinstance(reply["arguments"], dict)
            or hosted_oda.arguments_digest(reply["arguments"]) != frame["arguments_sha256"]):
        raise ValueError("An actual structured read is required. A directory listing or success message does not count.")
    if frame["account_check"]:
        before, after = (observed_addresses(reply[key]) for key in ("account_before", "account_after"))
        if before != after or [reference for reference, selected in before.items() if selected] != [
                frame["account_check"]["selected_address_id"]]:
            raise ValueError("The observed account or selected address changed. Reopen the original retailer connection.")
    provider, data = frame["provider"], reply["result"]
    if frame["transport"] == "browser":
        result = browser_products(provider, frame["arguments"], data)
        evidence = "duet_host_public_browser"
    else:
        result = connector_view(provider, frame["tool"], frame["arguments"], data, observed.isoformat())
        evidence = "duet_host_connector"
    return {"ok": True, "status": "store_read_observed", "evidence": evidence,
            "observed_at": observed.isoformat(), "provider": provider, "currency": STORES[provider]["currency"],
            "account": "host_reported_selected_address" if frame["account_check"] else "unverified",
            "result": result}


def handoff(request, app):
    provider, action = request["provider"], request.get("action")
    if provider not in STORES or action not in HANDOFFS:
        raise ValueError("Choose a supported retailer handoff.")
    store = STORES[provider]
    scope = {"provider": provider, "currency": store["currency"], "action": action}
    base = {"provider", "operation", "action"}
    link, selection = store["cart"], None
    if action == "cart":
        if request.keys() != base | {"list_ref"}:
            raise ValueError("Use the exact current shopping list reference.")
        shopping = build_list(app.store.read())
        if shopping["list_ref"] != request["list_ref"]:
            raise ValueError("The shopping list changed. Reopen it before preparing this handoff.")
        scope.update(list_ref=shopping["list_ref"], menu_ref=shopping["menu_ref"])
        selection = _page(shopping, {"limit": 20})
    elif action in {"edit_order", "cancel_order"}:
        if request.keys() != base | {"order_id"}:
            raise ValueError("Use the exact original order identifier.")
        order = safe_order_id(request["order_id"])
        if provider == "meny" and not re.fullmatch(r"[0-9]{1,20}", order):
            raise ValueError("Use the original numeric MENY order identifier.")
        scope["order_id"] = order
        link = store["orders"] + (f"/bestilling/{order}" if provider == "meny" else f"{order}/")
    else:
        expected = {"date"} if action == "delivery" else {"date", "payment", "maximum_total_minor"}
        if request.keys() != base | expected:
            raise ValueError("Use the exact delivery date and, at checkout, the chosen payment method and spending limit.")
        scope["date"] = hosted_oda.observed_date(request["date"])
        if action == "checkout":
            payment, limit = request["payment"], request["maximum_total_minor"]
            if (payment not in PAYMENT[provider]
                    or type(limit) is not int or not 0 < limit <= 10**9):
                raise ValueError("The payment method or spending limit does not match this retailer.")
            scope.update(payment=payment, maximum_total_minor=limit)
    return {"ok": True, "status": "owner_handoff", "scope": scope, "url": link, "shopping_list": selection,
            "dispatch": False, "outcome": "unverified",
            "next": "Check the original merchant account, cart or order before taking or repeating this step. "
                    "Complete the approved step yourself in the retail site, or resume the original managed Meal Concierge installation."}

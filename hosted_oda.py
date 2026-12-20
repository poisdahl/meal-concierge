"""Bound read-only responses supplied by the Dot's attached Oda plugin."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import re
import uuid

import oda_responses
from agent_views import project_agent_result
from core import HouseholdError, cart_contents, contains_line_controls, money_cents
from product_observations import MAX_PRODUCTS, normalize_retail_product_search, validated_retail_product_batches
from service_common import require_provider_identity, safe_order_id


CART_REQUEST = {"operation": "cart", "action": "get", "response_view": "agent"}
TOOLS = {"cart": {"get": "get_cart"}, "catalog": {"products": "product_search", "recipes": "recipe_search"},
         "delivery": {"list": "get_delivery_slots", "options": "get_delivery_slots"},
         "orders": {"list": "get_orders", "get": "get_order", "track": "order_tracking",
                    "change_handoff": "order_tracking"}}
PAYLOAD_FIELDS = {tool: operation for operation, actions in TOOLS.items() for tool in actions.values()}
CART_FIELDS = {"groups", "productQuantityCount", "totalGrossAmount", "totalBreakdown", "url"}
CART_LINKS = {"https://oda.com/no/cart/", "https://oda.com/no/cart"}
MATHEM_CART_LINKS = {"https://www.mathem.se/se/cart/", "https://www.mathem.se/se/cart"}
BREAKDOWN_FIELDS = {"subtotal", "productDiscounts", "couponDiscount", "surcharge",
                    "bottleDeposit", "packaging", "deliveryFee", "total"}
EVIDENCE = "host_supplied_oda_mcp"
TRACKING_STATUSES = {"unpaid_order", "unpaid_order_change", "paid_and_modifiable", "paid_and_not_modifiable",
                     "picking", "shipped", "delivered", "failed", "cancelled"}


def provider_fields(data, *, reject_purchase_markers=False):
    """Normalize only the Oda part of a host-supplied observation."""
    try:
        return oda_responses.fields(data, reject_purchase_markers=reject_purchase_markers)
    except oda_responses.ResponseError as exc:
        raise ValueError("the original Oda provider observation returned an error or ambiguous aliases") from exc


def tool_request(request):
    operation, action = request.get("operation"), request.get("action")
    tool = TOOLS.get(operation, {}).get(action) if isinstance(operation, str) and isinstance(action, str) else None
    if not tool or request.get("response_view") != "agent":
        raise ValueError("hosted Oda supports only cart get and the discovered read-only actions")
    extras = set(request) - {"operation", "action", "response_view"}
    if tool == "product_search" and "include_previously_bought" in extras:
        if type(request["include_previously_bought"]) is not bool:
            raise ValueError("include_previously_bought must be true or false")
        extras.remove("include_previously_bought")
    if (operation, action) == ("delivery", "options"):
        if extras:
            raise ValueError("one-off delivery options start with the store's current local date")
        return "get_cart", {}
    if tool == "get_cart" and not extras:
        return tool, {}
    if tool == "get_delivery_slots" and extras <= {"date"}:
        return tool, {"delivery_date": observed_date(request["date"])} if "date" in request else {}
    if tool in {"get_order", "order_tracking"} and extras == {"order_id"}:
        return tool, {"order_number": safe_order_id(request["order_id"])}
    if tool == "get_orders" and extras <= {"limit"}:
        return tool, page_arguments(request)
    if operation == "catalog" and extras <= {"query", "limit"}:
        query = request.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 200 or not query.isprintable():
            raise ValueError("hosted Oda search requires a bounded text query")
        if tool == "product_search":
            return tool, {"queries": [query.strip()], **page_arguments(request, maximum=MAX_PRODUCTS)}
        return tool, {"query": query.strip(), **page_arguments(request)}
    raise ValueError("unexpected arguments for the hosted Oda read")


def page_arguments(request, *, maximum=20):
    limit = request.get("limit", 5)
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"hosted Oda reads require a limit of 1 to {maximum}")
    return {"page": 1, "size": limit}


def observed_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("hosted Oda reads require an ISO calendar date")
    return date.fromisoformat(value).isoformat()


def issue(plugin, tool, arguments):
    issued = datetime.now(timezone.utc)
    return {"read_id": str(uuid.uuid4()), "plugin_id": plugin, "provider": "oda", "tool": tool,
            "arguments": arguments, "issued_at": issued.isoformat(),
            "expires_at": (issued + timedelta(minutes=5)).isoformat()}


def arguments_digest(arguments):
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, allow_nan=False).encode()).hexdigest()


def response_time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("hosted Oda observation requires its actual timezone-aware time")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("hosted Oda observation requires its actual timezone-aware time")
    return result


def money(value, *, signed=False):
    pattern = r"-?[0-9]{1,12}(?:[.,][0-9]{1,2})?" if signed else r"[0-9]{1,12}(?:[.,][0-9]{1,2})?"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("hosted Oda cart amount is invalid")
    return value.replace(",", ".")


def product_line(item, *, signed):
    product = item.get("product") if isinstance(item, dict) else None
    if not isinstance(product, dict):
        raise ValueError("hosted Oda cart product identity is unavailable")
    product_id, name = product.get("id"), product.get("name")
    if (type(product_id) is not int or not 0 < product_id <= 2**53 - 1
            or not isinstance(name, str) or not name.strip() or len(name) > 1_000 or contains_line_controls(name)):
        raise ValueError("hosted Oda cart product identity is unavailable")
    return {"product": {"id": product_id, "name": name}, "quantity": item.get("quantity"),
            "totalGrossAmount": money(item.get("totalGrossAmount"), signed=signed)}


def cart_line(item):
    return product_line(item, signed=False)


@dataclass
class OrderLedger:
    """The original purchases, separate merchant credits and their exact net goods."""
    purchases: dict
    credits: list
    goods: dict

    def history_digest(self, credits):
        if credits:
            return arguments_digest({"purchases": self.purchases, "credits": sorted(credits)})
        return None


def order_ledger(lines):
    purchases, credits = {}, []
    for line in lines:
        pid, name = line["product"]["id"], line["product"]["name"]
        count, price = line["quantity"], line["totalGrossAmount"]
        if type(count) is not int or not 0 < abs(count) <= 1_000_000 or (count < 0) != price.startswith("-"):
            raise ValueError("the signed Oda order quantity or amount is invalid")
        amount = int(Decimal(price) * 100)
        if count < 0:
            if amount >= 0:
                raise ValueError("the Oda credit requires a negative amount")
            credits.append((pid, name, -count, -amount))
        else:
            if pid in purchases:
                raise ValueError("the original Oda purchase lines require unique product IDs")
            purchases[pid] = {"name": name, "quantity": count, "amount_ore": amount}
    goods = {pid: line.copy() for pid, line in purchases.items()}
    for pid, name, count, amount in credits:
        balance = goods.get(pid)
        if balance is None or balance["name"] != name:
            raise ValueError("the Oda credit has no matching purchase")
        if count > balance["quantity"] or amount > balance["amount_ore"]:
            raise ValueError("the Oda credit exceeds the remaining purchase")
        balance["quantity"] -= count
        balance["amount_ore"] -= amount
        if not balance["quantity"] and balance["amount_ore"]:
            raise ValueError("the wholly credited Oda purchase has an unmatched amount")
    return OrderLedger(purchases, credits, goods)


def cart_view(cart, *, provider="oda"):
    links = MATHEM_CART_LINKS if provider == "mathem" else CART_LINKS
    label = "Mathem" if provider == "mathem" else "Oda"
    if (not isinstance(cart, dict) or set(cart) != CART_FIELDS or not isinstance(cart["groups"], list)
            or type(cart["productQuantityCount"]) is not int
            or not isinstance(cart["url"], str) or cart["url"] not in links):
        raise ValueError(f"incomplete hosted {label} cart result or unexpected {label} cart link")
    breakdown = cart["totalBreakdown"]
    if (not isinstance(breakdown, dict) or not BREAKDOWN_FIELDS <= breakdown.keys()
            or breakdown.keys() - BREAKDOWN_FIELDS - {"surchargeThresholdDescription"}):
        raise ValueError(f"incomplete or unrecognized hosted {label} cart breakdown")
    threshold = breakdown.get("surchargeThresholdDescription")
    if threshold is not None and (not isinstance(threshold, str) or len(threshold) > 1_000):
        raise ValueError(f"hosted {label} surcharge description is invalid")
    amounts = {key: money(breakdown[key], signed=key in {"productDiscounts", "couponDiscount"})
               for key in sorted(BREAKDOWN_FIELDS)}
    groups = []
    for group in cart["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("items"), list):
            raise ValueError(f"hosted {label} cart group is invalid")
        groups.append({"items": [cart_line(item) for item in group["items"]]})
    observed = {"groups": groups, "totalGrossAmount": money(cart["totalGrossAmount"]),
                "totalBreakdown": amounts, "productQuantityCount": cart["productQuantityCount"]}
    cart_contents(observed, require_quantities=True)
    if not observed["productQuantityCount"] or not any(
        Decimal(amounts[key]) for key in BREAKDOWN_FIELDS - {"subtotal", "total"}
    ):
        line_total = sum(Decimal(item["totalGrossAmount"]) for group in groups for item in group["items"])
        if line_total != Decimal(amounts["subtotal"]):
            raise ValueError(f"hosted {label} cart line totals do not match the subtotal")
    view = project_agent_result("cart", "get", observed, limit=20)
    if view.get("cart_normalization") is not None or "amounts" not in view:
        raise ValueError(f"hosted {label} cart totals could not be verified")
    lines = view["lines"]
    lines["truncated"] = lines.pop("next_offset", None) is not None
    return {**view, "provider": provider, "cart_url": cart["url"]}


def recipes(data, arguments, *, provider="oda"):
    values = data.get("recipes") if isinstance(data, dict) else None
    if (not isinstance(values, list) or len(values) > arguments["size"]
            or type(data.get("hasMore")) is not bool):
        raise ValueError("hosted Oda recipe search scope changed")
    rows = []
    for recipe in values:
        recipe_id = recipe.get("id") if isinstance(recipe, dict) else None
        title = recipe.get("title") if recipe_id is not None else None
        if (type(recipe_id) is not int or not 0 < recipe_id <= 2**53 - 1
                or not isinstance(title, str) or not title.strip() or len(title) > 300 or contains_line_controls(title)):
            raise ValueError("hosted Oda recipe identity is unavailable")
        row = {"recipe_id": recipe_id, "name": title}
        url = recipe.get("url")
        origins = {"oda": r"oda\.com/no", "mathem": r"www\.mathem\.se/se"}
        if (isinstance(url, str) and len(url) <= 2083
                and re.fullmatch(rf"https://{origins[provider]}/recipes/{recipe_id}(?:-[A-Za-z0-9._~-]+)?/?", url)):
            row["url"] = url
        rows.append(row)
    if len({row["recipe_id"] for row in rows}) != len(rows):
        raise ValueError("hosted Oda recipe search returned duplicate identities")
    return {"provider": provider, "query": arguments["query"], "recipes": rows, "has_more": data["hasMore"]}


def product_search_views(data, arguments, observed_at, *, provider="oda", evidence=EVIDENCE):
    if not isinstance(data, dict) or oda_responses.reports_error(data):
        raise ValueError("expected a successful structured Oda product search")
    if (not isinstance(arguments, dict) or arguments.keys() != {"queries", "page", "size"}
            or type(arguments["page"]) is not int or arguments["page"] != 1):
        raise ValueError("use the original first-page hosted Oda product search")
    size = arguments["size"]
    if type(size) is not int or not 1 <= size <= MAX_PRODUCTS:
        raise ValueError(f"hosted Oda product search requires a size of 1 to {MAX_PRODUCTS}")
    # The official app sometimes returns extra rows. Validate the whole bounded reply,
    # including conflicting duplicate IDs beyond the requested window, before offering choices.
    if provider == "oda":
        provider_fields({key: item for key, item in data.items() if key != "result"})
    batches = validated_retail_product_batches(data, arguments["queries"], size=size)
    views, products_by_id = {}, {}
    if observed_at is None:
        observed_at = datetime.now(timezone.utc).isoformat()

    def inspect_page(products):
        # The hosted product search schema supplies no ingredient or allergen labels.
        for product in products:
            product.pop("dietary_evidence", None)
            if any(contains_line_controls(text) for text in product["display"].values()):
                raise ValueError("hosted Oda product display contains control text")
            if products_by_id.setdefault(product["product_id"], product) != product:
                raise HouseholdError("Oda returned conflicting observations for the same product across search queries")

    for batch in batches:
        if provider != "oda":
            raw = batch.get("products")
            if oda_responses.reports_error(batch) or (isinstance(raw, list) and any(map(oda_responses.reports_error, raw))):
                raise ValueError("expected a successful structured Oda product search")
        try:
            view = normalize_retail_product_search({"result": [batch]}, observed_at=observed_at, provider=provider,
                                                   requested_size=size, inspect_hosted_page=inspect_page)
        except oda_responses.ResponseError as exc:
            raise ValueError("expected a successful structured Oda product search") from exc
        view["scope"].update(semantics="bounded_provider_order", evidence=evidence)
        views[batch["query"]] = view
    return views


def catalog_view(tool, data, arguments, observed_at, *, provider="oda", evidence=EVIDENCE,
                 include_previously_bought=False):
    if tool == "product_search":
        views = product_search_views(data, arguments, observed_at, provider=provider, evidence=evidence)
        view = views[arguments["queries"][0]]
        if provider == "oda" and include_previously_bought is True and len(arguments["queries"]) == 1:
            oda_responses.show_previous_purchases(view["products"], data["result"][0]["products"])
        return view
    return recipes(provider_fields(data) if provider == "oda" else data, arguments, provider=provider)


def delivery_view(data, arguments):
    from retail_mcp import normalize_retail_delivery_slot, normalize_retail_delivery_slots

    observed = observed_date(data.get("deliveryDate") if isinstance(data, dict) else None)
    if "delivery_date" in arguments and observed != arguments["delivery_date"]:
        raise ValueError("hosted Oda delivery date changed")
    slots = data.get("slots")
    if not isinstance(slots, list) or len(slots) > 400:
        raise ValueError("hosted Oda delivery slot scope changed")
    seen, selected = set(), []
    for raw in slots:
        slot = normalize_retail_delivery_slot(raw)
        reference = slot["slot_ref"]
        if (raw["price"] is not None and not isinstance(raw["price"], str) or reference.rsplit(":", 1)[0] != f"oda:{observed}"
                or reference in seen):
            raise ValueError("hosted Oda delivery slot identity changed")
        seen.add(reference)
        if slot["selected"]:
            selected.append((slot, raw))
    if len(selected) > 1:
        raise ValueError("hosted Oda delivery selection is ambiguous")
    result = normalize_retail_delivery_slots(data)
    if selected and selected[0][1]["isFull"] and not selected[0][1]["isUnavailable"]:
        result["current_selected"] = selected[0][0]
    return result


def order_row(order, *, include_products=False, allow_credits=False, currency="NOK"):
    if not isinstance(order, dict) or not isinstance(order.get("orderNumber"), str):
        raise ValueError("hosted Oda order identity is unavailable")
    order_id = safe_order_id(order["orderNumber"])
    total, products = order.get("grossAmount"), order.get("products")
    if (order.get("currency") != currency or type(total) not in (int, float)
            or not 0 <= total <= 10**12 or not math.isfinite(total) or not isinstance(products, list)):
        raise ValueError("hosted Oda order amounts or lines are unavailable")
    summary = {"orderNumber": order_id, "deliveryDate": observed_date(order.get("deliveryDate")),
               "currency": currency, "grossAmount": total}
    if include_products:
        lines = [product_line(line, signed=allow_credits) for line in products]
        if allow_credits and any(line["totalGrossAmount"].startswith("-") for line in lines):
            order_ledger(lines)
        else:
            cart_contents({"items": lines}, require_quantities=True)
        summary["products"] = lines
    return summary


def require_order_number(data, expected, *, tracking=False):
    require_provider_identity(data, expected, tracking=tracking)
    if data.get("orderNumber") != expected:
        raise ValueError("hosted Oda orderNumber does not match the original request")


def orders_view(tool, data, arguments, *, provider="oda"):
    currency = "SEK" if provider == "mathem" else "NOK"
    if tool == "get_orders":
        orders = data.get("orders") if isinstance(data, dict) else None
        if (not isinstance(orders, list) or len(orders) > arguments["size"]
                or type(data.get("hasMore")) is not bool):
            raise ValueError("hosted Oda order list scope changed")
        rows = [order_row(order, currency=currency) for order in orders]
        if len({row["orderNumber"] for row in rows}) != len(rows):
            raise ValueError("hosted Oda returned duplicate order identities")
        result = project_agent_result("orders", "list", {"orders": rows}, limit=arguments["size"])
        displayed = result["orders"]
        displayed["truncated"] = displayed.pop("next_offset", None) is not None
        return {**result, "provider": provider, "has_more": data["hasMore"],
                "next": "Use the exact listed order ID for its host-reported detail or tracking."}
    require_order_number(data, arguments["order_number"], tracking=tool == "order_tracking")
    if tool == "get_order":
        result = project_agent_result("orders", "get", {"order": order_row(data, include_products=True,
                                                                          allow_credits=True, currency=currency)}, limit=20)
        items = result["order_items"]
        items["truncated"] = items.pop("next_offset", None) is not None
        return {**result, "provider": provider}
    status = data.get("status")
    if not isinstance(status, str) or status not in TRACKING_STATUSES:
        raise ValueError("hosted Oda tracking status is unavailable")
    return {"provider": provider, "order_id": arguments["order_number"], "status": status}


def order_change_handoff(tracking, order, browser, addresses):
    order_id = tracking["order_id"]
    if tracking["status"] != "paid_and_modifiable":
        return {**tracking, "handoff_ready": False}
    from oda_browser import OdaBrowser
    from hosted_oda_cart import address_selection

    url = OdaBrowser._order_url(order_id)
    address = address_selection(addresses)["selected"]
    fields = {"url", "browser_id", "tab_id", "address_edit_path", "order_number", "total_ore",
              "delivery_date", "available_changes"}
    if (not isinstance(browser, dict) or browser.keys() != fields or browser["url"] != url
            or browser["order_number"] != order_id or browser["address_edit_path"] != f"/no/account/delivery/edit/{address}/"
            or any(not isinstance(browser[field], str) or not 1 <= len(browser[field]) <= 150
                   or not browser[field].isprintable() for field in ("browser_id", "tab_id"))):
        raise ValueError("verify the exact order in the dedicated Oda browser on the same account")
    available = browser["available_changes"]
    if (not isinstance(available, list) or not available
            or any(change not in ("items", "delivery", "cancel") for change in available)
            or len(set(available)) != len(available)):
        raise ValueError("no supported change control was verified on the original Oda order")
    if not isinstance(order, dict) or oda_responses.reports_error(order):
        raise ValueError("the original Oda order detail is unavailable")
    order = provider_fields(order)
    if "deliveryAddressId" in order and (type(order["deliveryAddressId"]) is not int
                                           or order["deliveryAddressId"] != address):
        raise ValueError("the Oda order belongs to a different delivery address")
    detail = orders_view("get_order", order, {"order_number": order_id})
    if (type(browser["total_ore"]) is not int or browser["total_ore"] != money_cents(order["grossAmount"])
            or browser["delivery_date"] != order["deliveryDate"]):
        raise ValueError("the signed-in Oda order amount or delivery date differs from the merchant order")
    return {**tracking, "handoff_ready": True, "available_changes": available, "order": detail,
            "order_url": url, "dispatch": False, "completion": "in_shop_with_owner"}


def complete(frame, reply):
    common = {"read_id", "plugin_id", "tool", "observed_at"}
    tool = frame["tool"]
    field = PAYLOAD_FIELDS[tool]
    result_shapes = [common | {field, "arguments"}, common | {"error"}]
    change_handoff = frame.get("purpose") == "change_handoff"
    options = frame.get("purpose") == "delivery_options"
    if change_handoff:
        result_shapes = [common | {field, "arguments", "order", "browser", "addresses"}, common | {"error"}]
    elif options:
        result_shapes = [common | {"cart", "arguments", "delivery_reads"}, common | {"error"}]
    elif field == "cart":
        result_shapes.append(common | {field})
    if not isinstance(reply, dict) or set(reply) not in result_shapes:
        fields = ", ".join(sorted(result_shapes[0]))
        raise ValueError(f"expected Oda success fields ({fields}) or a hosted-unavailable ending")
    if any(reply[key] != frame[key] for key in ("read_id", "plugin_id", "tool")):
        raise ValueError("reply does not match the original hosted Oda request")
    observation = response_time(reply["observed_at"])
    checked = datetime.now(timezone.utc)
    if not response_time(frame["issued_at"]) <= observation <= checked < response_time(frame["expires_at"]):
        raise ValueError("the original hosted Oda read expired or the observation time changed")
    if "error" in reply:
        if reply["error"] != "unavailable":
            raise ValueError("report only the fixed hosted Oda unavailable status")
        return {"ok": False, "status": "hosted_oda_unavailable",
                "next": "Check the original Oda plugin and authorization before asking for a new read."}
    data = reply[field]
    if not isinstance(data, dict) or oda_responses.reports_error(data):
        raise ValueError("expected a successful structured Oda result")
    arguments = reply.get("arguments")
    if field == "cart" and "arguments" in reply and arguments != {}:
        raise ValueError("the hosted Oda cart read takes no arguments")
    if field != "cart" and (not isinstance(arguments, dict) or arguments_digest(arguments) != frame["arguments_sha256"]):
        raise ValueError("arguments do not match the original hosted Oda request")
    if field != "catalog":
        data = provider_fields(data)
    if options:
        from hosted_oda_options import observed_options

        result, last_observation = observed_options(frame, data, reply["delivery_reads"], observation, checked)
        return {"ok": True, "status": "delivery_options_read", "observed_at": last_observation.isoformat(),
                "evidence": EVIDENCE, "result": result}
    if field == "cart":
        result = cart_view(data)
    elif field == "catalog":
        result = catalog_view(tool, data, arguments, observation.isoformat(),
                              include_previously_bought=frame.get("include_previously_bought", False))
    elif field == "delivery":
        result = delivery_view(data, arguments)
    else:
        result = orders_view(tool, data, arguments)
    if change_handoff:
        result = order_change_handoff(result, reply["order"], reply["browser"], reply["addresses"])
    return {"ok": True, "status": "order_change_review" if change_handoff else f"{field}_read", "observed_at": observation.isoformat(),
            "evidence": EVIDENCE, "result": result}

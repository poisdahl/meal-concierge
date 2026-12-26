"""Current Mathem catalog prices for selected measured rows of a saved list."""
from core import HouseholdError
from dietary_assessment import assess
import menu_planning as mp
from product_planner import MAX_REQUIREMENTS, build_product_plan, ingredient_search, nonfood_candidate
from shopping_lists import build_list, effective_ingredient_decisions


def _priced_packages(selection, observed):
    # Mathem currently provides one ordinary price per package. Richer offers
    # need their own evidenced unit price before they can be shown as a quote.
    products = selection.get("products", [])
    if len(products) != 1:
        return None
    product = products[0]
    matches = [p for p in observed.get("products", []) if p["product_ref"] == product["product_ref"]]
    if len(matches) != 1 or len(matches[0]["purchase_options"]) != 1:
        return None
    offer = matches[0]
    price = offer["purchase_options"][0]
    kind = price.get("price_kind")
    amount = price.get("estimated_merchandise_ore") if kind == "estimate" else price.get("merchandise_ore")
    count = product["quantity"]
    if (kind not in {"exact", "estimate"} or price.get("package_count") != 1
            or price.get("eligibility") != "confirmed" or price.get("offer_kind") != "regular"
            or type(amount) is not int or amount < 0 or type(count) is not int or count < 1
            or not offer.get("package") or amount * count != product.get("merchandise_ore")):
        return None
    return {"status": "priced", "product_ref": product["product_ref"], "name": product["name"],
            "package": offer["package"], "package_count": count, "price_status": kind, "package_price_ore": amount,
            "merchandise_ore": product["merchandise_ore"], "coverage_status": selection.get("coverage_status", "exact"),
            "counts_toward_total": selection.get("counts_toward_cart_and_totals", True),
            "dietary_assessments": product.get("dietary_assessments", [])}


def _ineligible_refs(profile, observations):
    # Different searches can return the same SKU. Keep a known exclusion
    # across every occurrence, even if another result carries less detail.
    return {p["product_ref"] for obs in observations.values() for p in obs.get("products", [])
            if p["availability"] != "available" or nonfood_candidate(p)
            or any(finding["blocked"] for finding in assess(profile, p))}


def selected_quote(app, request):
    required = {"operation", "action", "menu_ref", "list_ref", "selected_requirement_ids"}
    if not required <= request.keys() <= required | {"candidate_approvals"}:
        raise HouseholdError("quote requires menu_ref, list_ref, selected_requirement_ids and optional candidate_approvals")
    state = app.store.read()
    saved = build_list(state)
    if (not saved["menu_ref"] or mp.canonical(saved["menu_ref"]) != mp.canonical(request["menu_ref"])
            or saved["list_ref"] != request["list_ref"]):
        raise HouseholdError("read the current saved shopping list and use its exact menu_ref and list_ref")
    ids = request["selected_requirement_ids"]
    measured = {row["id"] for row in saved["items"] if row["kind"] == "ingredient"}
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_REQUIREMENTS
            or any(not isinstance(key, str) or key not in measured for key in ids) or len(set(ids)) != len(ids)):
        raise HouseholdError("select distinct measured ingredient IDs from the current saved shopping list")
    choices = request.get("candidate_approvals", [])
    if (not isinstance(choices, list) or len(choices) > len(ids)
            or any(not isinstance(row, dict) or row.keys() != {"requirement_id", "candidate_refs"}
                   or not isinstance(row["requirement_id"], str) or row["requirement_id"] not in ids
                   or not isinstance(row["candidate_refs"], list) or len(row["candidate_refs"]) != 1
                   or type(row["candidate_refs"][0]) is not int or row["candidate_refs"][0] <= 0 for row in choices)
            or len({row["requirement_id"] for row in choices}) != len(choices)):
        raise HouseholdError("choose one observed Mathem product ID per reviewed ingredient using candidate_approvals")
    menu = mp.with_current_stock(state["menu"], state)
    decisions, _ = effective_ingredient_decisions(state, menu)
    # Use the normal Swedish search, trusted recipe product hints, and bounded
    # provider scope. Quote-only reads need no persisted preparation or cart.
    observations = app._product_observations(menu, ingredient_decisions=decisions,
                                             selected_requirement_ids=ids, deadline=app.provider_client.deadline)
    binding = {"menu_ref": saved["menu_ref"], "list_ref": saved["list_ref"]}
    arguments = dict(provider="mathem", binding=binding, menu=mp.shopping_menu(menu), observations=observations,
                     ingredient_decisions=decisions, selected_requirement_ids=ids, dietary_profile=state["profile"],
                     price_mode="estimate")
    plan = build_product_plan(**arguments, candidate_approvals=choices)
    ineligible = _ineligible_refs(state["profile"], observations)
    automatic = []
    for row in plan["requirements"]:
        if row.get("candidate_approval"):
            continue
        observed = observations.get(row["requirement_id"], {})
        hints = {hint["product_ref"] for hint in row.get("product_hints", []) if hint.get("provider") == "mathem"}
        query = ingredient_search(row["identity"], "mathem")
        matches = [product["product_ref"] for product in observed.get("products", [])
                   if product["product_ref"] not in ineligible and
                   (product["product_ref"] in hints or product["name"].casefold() == query.casefold()
                    or product["name"].casefold() == (observed.get("scope", {}).get("provider_query") or query).casefold())]
        if len(matches) == 1:
            automatic.append({"requirement_id": row["requirement_id"], "candidate_refs": matches})
    selected = [*choices, *automatic]
    reviewed = {choice["requirement_id"]: choice["candidate_refs"][0] for choice in selected}
    if selected:
        # A detail reread must never turn an existing catalog exclusion into
        # a quote, even if the detail returns less complete allergen evidence.
        review = [approval for approval in selected if approval["candidate_refs"][0] not in ineligible]
        app._observe_selected_product_diet(state["profile"], observations, review, app.provider_client.deadline, {"reads": 0})
        ineligible.update(_ineligible_refs(state["profile"], observations))
        plan = build_product_plan(**arguments, candidate_approvals=selected)

    items = []
    foods = {row["requirement_id"]: ingredient_search(row["identity"], "mathem") for row in plan["requirements"]}
    for row in plan["requirements"]:
        key = row["requirement_id"]
        observed = observations.get(key, {})
        item = {"requirement_id": key, "ingredient": row["item"], "required": row["quantity"], "unit": row["unit"]}
        selection = row.get("selection")
        priced = _priced_packages(selection, observed) if selection else None
        allocation = (selection or {}).get("shared_package_allocation")
        if allocation and len({foods[ref] for ref in allocation["requirement_ids"]}) != 1:
            priced = None
        if priced and priced["product_ref"] == reviewed.get(key) and priced["product_ref"] not in ineligible:
            item.update(priced)
            if allocation:
                item["shared_package_allocation"] = allocation
        else:
            reasons = [u["reason"] for u in plan["unresolved_requirements"] if u.get("requirement_id") == key]
            item.update(status="unresolved", merchandise_ore=None, reasons=reasons or ["package_price_or_allocation_unverified"],
                        candidates=[{"product_ref": p["product_ref"], "name": p["name"], "display": p["display"],
                                     "availability": p["availability"]} for p in observed.get("products", [])
                                     if not observed.get("unavailable_reason") and p["product_ref"] not in ineligible])
        items.append(item)
    latest = app.store.read()
    if build_list(latest)["list_ref"] != saved["list_ref"] or latest["profile"] != state["profile"]:
        raise HouseholdError("the saved shopping list or household changed during the quote; read the current list")
    complete = all(row["status"] == "priced" for row in items)
    subtotal = sum(row["merchandise_ore"] for row in items if row.get("counts_toward_total"))
    return {"status": "quoted" if complete else "needs_review", **binding, "provider": "mathem",
            "shopping_scope": "selected_ingredients", "selected_requirement_ids": ids, "items": items,
            "currency": "SEK", "quantity_scope": "saved_list_after_recorded_stock_before_cart_credit",
            "priced_merchandise_subtotal_ore": subtotal,
            "merchandise_ore": subtotal if complete else None,
            "estimated": any(row.get("price_status") == "estimate" for row in items), "cart_changed": False,
            "excluded_costs": ["deposit", "delivery", "bags", "checkout_fees"],
            **({} if complete else {"next": "Review any matching observed Mathem product. Repeat shopping_list quote "
                "with the same list and selected IDs, and candidate_approvals of {requirement_id,candidate_refs:[product_ref]}. "
                "Keep unavailable prices unresolved."})}

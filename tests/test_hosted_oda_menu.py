"""Saved-menu merchandising and reversible hosted cart application."""
from contextlib import nullcontext
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hosted_oda
import hosted_oda_cart as cart
import hosted_oda_menu as menu
import install
from shopping_lists import build_list
from core import HouseholdError


TOMATO = 291
PASTA = 873
OATS = 541
TOMATO_PRICE = 1290
PASTA_PRICE = 2150
OATS_PRICE = 2490


def amount(ore):
    return f"{Decimal(ore) / 100:.2f}"


def cart_data(quantities=None, *, tomato_price=TOMATO_PRICE, oats_price=OATS_PRICE, grouped=False):
    prices = {TOMATO: tomato_price, PASTA: PASTA_PRICE, OATS: oats_price}
    products = {TOMATO: ("Synthetic chopped tomatoes", "400 g"), PASTA: ("Synthetic spaghetti", "500 g"),
                OATS: ("Synthetic oats", "1 kg")}
    items = [{"product": {"id": ref, "name": products[ref][0],
                          "description": products[ref][1], "price": amount(prices[ref])},
              "quantity": quantity,
              "totalGrossAmount": amount(prices[ref] * quantity)} for ref, quantity in (quantities or {}).items()]
    subtotal = amount(sum(prices[ref] * quantity for ref, quantity in (quantities or {}).items()))
    group = {"items": items}
    if grouped:
        group.update(id=42, groupType="recipes", title="Unexpected group")
    return {"groups": [group] if items else [], "productQuantityCount": sum((quantities or {}).values()),
            "totalGrossAmount": subtotal, "url": "https://oda.com/no/cart/", "deliverySlot": None,
            "totalBreakdown": {**dict.fromkeys(hosted_oda.BREAKDOWN_FIELDS, "0.00"), "subtotal": subtotal, "total": subtotal}}


class HostedOdaMenuTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.state = self.root / "planning", self.root / "oda-state"
        self.home.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        program, planning_state = self.root / "program", self.home / "state"
        release = program / "release"
        release.mkdir(parents=True)
        (program / "current").symlink_to(release, target_is_directory=True)
        planning_state.mkdir(mode=0o700)
        self.planning_file = planning_state / "state.json"
        settings = self.home / "config.json"
        install.write_json(self.home / "runtime.json", {"manager": "external", "home": str(self.home),
                           "code_root": str(program), "release": str(release),
                           "paths": {"state": str(planning_state), "config": str(settings)}})
        install.write_json(program / "owner.json", {"home": str(self.home)})
        install.write_json(settings, {"provider": "none"})
        saved = {"menu_id": "menu_synthetic_oda", "revision": 1, "digest": "d" * 64, "phase": "draft",
                 "dishes": [{"shopping_requirements": [
                     {"item": "Hakkede tomater", "quantity": 600, "unit": "g", "scalable": True},
                     {"item": "Spagetti", "quantity": 250, "unit": "g", "scalable": True}]}], "salads": []}
        self.planning = {"provider": "none", "menu": saved, "profile": {},
                         "menu_ingredient_decisions": {
                             "menu_ref": {key: saved[key] for key in ("menu_id", "revision", "digest")},
                             "decisions": [{"source": {"collection": "dishes", "recipe_index": 0, "ingredient_index": 0},
                                            "action": "have_quantity", "quantity": 40, "unit": "g"}]}}
        install.write_json(self.planning_file, self.planning)
        self.enterContext(patch.object(menu.install, "data_ownership", side_effect=lambda _: nullcontext()))
        self.enterContext(patch.object(cart, "DOT_WORKSPACE", self.root))
        self.registry = self.root / cart.REGISTRY_NAME
        self.identifier = str(uuid.uuid4())
        self.build = {"source_commit": "a" * 40, "source_sha256": "b" * 64,
                      "installed_runtime_sha256": "c" * 64}
        self.addresses = [{"id": 99, "isSelected": True}]
        context = menu.menu_source(self.planning, str(self.home))
        self.source = context["binding"]
        self.choices = {row["requirement_id"]: TOMATO if "tomat" in row["item"].lower() else PASTA
                        for row in context["requirements"]}

    def step(self, action, **fields):
        return cart.run(self.state, self.registry, self.identifier, {"action": action, **fields},
                        "plugin_fixture", self.build)

    def begin(self, mode="restore", **overrides):
        return self.step("begin_menu", **{
            "planning_home": str(self.home), "mode": mode, "isolated_new_cart": True,
            "authorized_addresses": self.addresses,
            **{key: self.source[key] for key in ("menu_ref", "list_ref", "stock_ref")}, **overrides,
        })

    def reads(self, response, *, data=None, price=TOMATO_PRICE, catalog=None):
        frame = response["hosted_request"]
        observed = cart.now().isoformat()
        fields = {"frame_id": frame["frame_id"], "plugin_id": frame["plugin_id"],
                  "addresses": self.addresses, "address_observed_at": observed}
        searches = []
        for tool in frame["tools"]:
            if tool["tool"] == "product_search":
                products = []
                for query in tool["arguments"]["queries"]:
                    if catalog is not None:
                        products.append({"query": query, "hasMore": False, "products": catalog[query]})
                        continue
                    is_tomato = "tomat" in query.lower()
                    products.append({"query": query, "hasMore": False, "products": [{
                        "id": TOMATO if is_tomato else PASTA,
                        "name": "Synthetic chopped tomatoes" if is_tomato else "Synthetic spaghetti",
                        "availability": {"isAvailable": True}, "description": "400 g" if is_tomato else "500 g",
                        "price": amount(price if is_tomato else PASTA_PRICE),
                    }]})
                searches.append((tool["arguments"], {"result": products[::-1]}))
            if tool["tool"] == "get_cart":
                fields.update(cart=cart_data() if data is None else data, cart_observed_at=observed)
        if searches:
            fields["products_observed_at"] = observed
            fields["catalog_arguments"], fields["catalog"] = searches[0]
            if len(searches) > 1:
                fields["catalog_arguments"] = [args for args, _ in searches]
                fields["catalog"] = [{"observed_at": observed, "response": reply} for _, reply in searches]
        return fields

    def test_planning_state_can_exceed_a_single_menu_but_remains_bounded(self):
        import on_demand
        self.planning["history"] = "x" * on_demand.MAX_MENU
        install.write_json(self.planning_file, self.planning)
        with menu.planning_household(str(self.home), self.root) as (_, _, state):
            self.assertEqual(state["menu"], self.planning["menu"])
        with self.assertRaises(ValueError):
            on_demand._read_file(self.planning_file, on_demand.MAX_MENU)
        with self.planning_file.open("r+b") as stream:
            stream.truncate(on_demand.MAX_HOUSEHOLD_STATE + 1)
        with self.assertRaisesRegex(ValueError, "bounded"):
            with menu.planning_household(str(self.home), self.root):
                self.fail("oversized state was loaded")

    def test_fresh_root_search_keeps_the_saved_ingredient_and_original_query_receipts(self):
        labels = ("Finrevet fersk ingefær", "revet gulrot", "malt ingefær", "revet ost",
                  "fersk ingefær", "gulrøtter", "revne gulrøtter i lake")
        context = {"requirements": [{"item": label, "requirement_id": str(i), "quantity": 1, "unit": "g"}
                                    for i, label in enumerate(labels)]}
        queries = menu.search_arguments(context)["queries"]
        self.assertEqual(queries, ["ingefær", "gulrot", "malt ingefær", "revet ost", "revne gulrøtter i lake"])
        views = {query: {"scope": {"has_more": False}, "products": []} for query in queries}
        self.assertEqual([row["ingredient"] for row in menu.candidates(context, views)], list(labels))
        old_view = {"scope": {"has_more": True}, "products": []}
        views["finrevet fersk ingefær"] = old_view
        self.assertIs(menu.observed_ingredient(context["requirements"][0], views), old_view)

    def ginger_requirements(self, first, second, *, other="ingefær", unit="g"):
        self.planning["menu"]["dishes"][0]["shopping_requirements"] = [
            {"item": "revet ingefær", "quantity": first, "unit": "g", "scalable": True},
            {"item": other, "quantity": second, "unit": unit, "scalable": True},
            {"item": "Spagetti", "quantity": 300, "unit": "g", "scalable": True}]
        self.planning.pop("menu_ingredient_decisions", None)
        install.write_json(self.planning_file, self.planning)
        context = menu.menu_source(self.planning, str(self.home))
        self.source = context["binding"]
        choices = {r["requirement_id"]: TOMATO for r in context["requirements"] if r["item"] != "Spagetti"}
        product = {"id": TOMATO, "name": "Synthetic fresh ginger", "price": amount(TOMATO_PRICE),
                   "description": "100 g", "availability": {"isAvailable": True}}
        return choices, product

    def test_shared_ginger_combines_measured_portions_before_rounding_and_credits_cart_once(self):
        for needs, credited, expected, other in [((10, 15), 0, 1, "ingefær"), ((65, 55), 1, 2, "fersk ingefær")]:
            with self.subTest(needs=needs):
                choices, product = self.ginger_requirements(*needs, other=other)
                def basket(count):
                    data = cart_data({TOMATO: count} if count else {})
                    if count:
                        data["groups"][0]["items"][0]["product"] = product
                    return data
                def read(frame, count):
                    return self.reads(frame, catalog={"ingefær": [product]}, data=basket(count))

                ids = sorted(choices)
                baseline = basket(credited)
                first = self.step("begin_menu", planning_home=str(self.home), mode="compare",
                                  authorized_addresses=self.addresses, selected_requirement_ids=ids,
                                  **{k: self.source[k] for k in ("menu_ref", "list_ref", "stock_ref")})
                found = self.step("observe_menu_search", **read(first, credited))
                self.assertEqual(len(found["candidates"]), 2)
                viewed = self.step("select_menu", choices=choices)
                self.assertEqual(viewed["status"], "unchanged")
                line, = viewed["quote"]["items"]
                self.assertEqual((line["package_count"], line["existing_package_count"], line["additional_package_count"]),
                                 (expected, credited, expected - credited))
                self.assertEqual(line["required"], {"numerator": sum(needs), "denominator": 1})
                self.assertEqual({row["ingredient"]: row["required"]["numerator"] for row in line["shared_requirements"]},
                                 {"revet ingefær": needs[0], other: needs[1]})
                self.assertEqual(sorted(row["requirement_id"] for row in line["shared_requirements"]), ids)
                self.assertCountEqual([row["sources"][0]["ingredient_index"] for row in line["shared_requirements"]], [0, 1])
                self.assertEqual(viewed["quote"]["selection_summary"]["excluded_measured_rows"], 1)
                self.assertEqual(viewed["quote"]["merchandise_ore"], expected * TOMATO_PRICE)

                self.identifier = str(uuid.uuid4())
                first = self.begin("keep", preserve_existing=True, selected_requirement_ids=ids)
                self.step("observe_menu_search", **read(first, credited))
                with self.assertRaisesRegex(ValueError, "each measured requirement"):
                    self.step("select_menu", choices={ids[0]: TOMATO})
                reviewed = self.step("select_menu", choices=choices)
                checking = self.step("approve_menu", review_digest=reviewed["review_digest"])
                self.step("observe", **read(checking, credited))
                write = self.step("observe", **read(self.step("add"), credited))
                self.assertEqual(write["hosted_request"]["arguments"]["operations"],
                                 [{"productId": TOMATO, "quantity": expected - credited}])
                applied = self.step("observe", **read(self.ack(write, basket(expected)), expected))
                self.assertEqual((applied["status"], applied["dispatch"]), ("applied", False))
                original, self.identifier = self.identifier, str(uuid.uuid4())
                undo = self.step("restore_menu", applied_operation_id=original)
                inverse = self.step("observe", **read(undo, expected))
                self.assertEqual(inverse["hosted_request"]["arguments"]["operations"],
                                 [{"productId": TOMATO, "quantity": credited - expected}])
                final = self.step("observe", **read(self.ack(inverse, baseline), credited))
                self.assertTrue(final["restored_lines_match"] and final["restoration_amounts_match"])

                self.identifier = str(uuid.uuid4())
                subset = self.begin("keep", selected_requirement_ids=ids[:1])
                self.step("observe_menu_search", **read(subset, 0))
                solo, = self.step("select_menu", choices={ids[0]: TOMATO})["quote"]["items"]
                self.assertNotIn("shared_requirements", solo)
                self.assertEqual((solo["requirement_id"], solo["package_count"]), (ids[0], 1))
                self.step("abort")
                self.identifier = str(uuid.uuid4())

    def test_shared_sku_requires_same_food_measure_and_equivalent_product_observations(self):
        for other, unit, practical in (("malt ingefær", "g", False), ("ingefær", "stk", False),
                                       ("ingefær", "g", True), ("ingefær", "g", False)):
            with self.subTest(other=other, unit=unit, practical=practical):
                choices, product = self.ginger_requirements(10, 15, other=other, unit=unit)
                first = self.begin("keep", selected_requirement_ids=sorted(choices))
                args = first["hosted_request"]["tools"][1]["arguments"]
                catalog = {query: [product] for query in args["queries"]}
                self.step("observe_menu_search", **self.reads(first, catalog=catalog))
                if practical:
                    choices = {k: {"product_id": TOMATO, "package_count": 1, "quantity_basis": "One bag"} for k in choices}
                if other == "ingefær" and unit == "g" and not practical:
                    # Older journals can have a separate query for the prepared row.
                    # Identical parsed weights alone cannot equate different labels.
                    context = menu.menu_source(self.planning, str(self.home), sorted(choices))
                    views = {}
                    for query, label in (("ingefær", "100 g"), ("revet ingefær", "Sweetened, 100 g")):
                        arguments = {"queries": [query], "size": 5, "page": 1}
                        response = {"result": [{"query": query, "hasMore": False,
                                                "products": [{**product, "description": label}]}]}
                        views.update(hosted_oda.product_search_views(response, arguments, cart.now().isoformat()))
                    with self.assertRaisesRegex(ValueError, "identical observed product"):
                        menu.quote(context, views, choices)
                else:
                    with self.assertRaises(ValueError):
                        self.step("select_menu", choices=choices)
                self.assertFalse(self.step("status")["dispatch"])
                self.step("abort")
                self.identifier = str(uuid.uuid4())

    def test_verified_boil_in_bag_descriptions_keep_both_merchant_orders(self):
        digest = menu.package_description_digest
        self.assertEqual(digest("8x125g, Boil-in-bag, 1 kg"), digest("Boil-in-bag 8x125g, 1 kg"))
        self.assertNotEqual(digest("8x125g, Boil-in-bag, 1 kg"), digest("Boil-in-bag 8x125g, 900 g"))
        self.assertNotEqual(digest("8x125g, Boil-in-bag, 1 kg"), digest("8x125g, 1 kg"))

    def test_weekly_menu_one_review_and_write_across_search_batches(self):
        count = 64
        rows = [{"item": f"Fixture grain {i}", "quantity": 600, "unit": "g", "scalable": True}
                for i in range(count)]
        self.planning["menu"]["dishes"][0]["shopping_requirements"] = rows
        self.planning.pop("menu_ingredient_decisions")
        install.write_json(self.planning_file, self.planning)
        context = menu.menu_source(self.planning, str(self.home))
        self.source = context["binding"]
        choices, catalog = {}, {}
        filled = cart_data()
        items = []
        for i, row in enumerate(context["requirements"]):
            query = menu.ingredient_search(row["item"], "oda")
            candidates = [{"id": 1000 + i * 5 + j, "name": f"{query} {j}", "description": "500 g",
                           "availability": {"isAvailable": True}, "price": "10.00"} for j in range(5)]
            candidates[-1]["description"] = "150 g"
            catalog[query] = candidates
            product = candidates[0]
            choices[row["requirement_id"]] = product["id"]
            items.append({"product": product, "quantity": 2, "totalGrossAmount": "20.00"})
        first_query, last_query = next(iter(catalog)), next(reversed(catalog))
        # A later search batch can also list the selected SKU under a different
        # requirement. Only the chosen candidate's own package label binds it.
        catalog[last_query][-2] = {**catalog[first_query][0], "description": "Other label, 500 g"}
        filled.update(groups=[{"items": items}], productQuantityCount=count * 2,
                      totalGrossAmount=amount(count * 2000))
        filled["totalBreakdown"].update(total=filled["totalGrossAmount"], subtotal=filled["totalGrossAmount"])
        first = self.begin("keep", preserve_existing=True)
        reading = self.reads(first, catalog=catalog)
        self.assertEqual([len(args["queries"]) for args in reading["catalog_arguments"]], [8] * 8)
        for bad in (reading["catalog"][:-1], reading["catalog"][::-1],
                    [{**reading["catalog"][0], "observed_at": "2000-01-01T00:00:00+00:00"}, *reading["catalog"][1:]]):
            with self.assertRaises((ValueError, HouseholdError)):
                self.step("observe_menu_search", **{**reading, "catalog": bad})
            self.assertEqual(self.step("status")["status"], "menu_search")
        found = self.step("observe_menu_search", **reading)
        self.assertEqual(len(found["candidates"]), count)
        excess = {ref: pid + 4 for ref, pid in choices.items()}
        with self.assertRaisesRegex(ValueError, "weekly shopping limit"):
            self.step("select_menu", choices=excess)
        review = self.step("select_menu", choices=choices)
        self.assertEqual(review["quote"]["package_count"], count * 2)
        fresh = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(fresh))
        preflight = self.step("add")
        changed = deepcopy(catalog)
        changed[last_query][0]["price"] = "10.01"
        with self.assertRaisesRegex(ValueError, "price changed"):
            self.step("observe", **self.reads(preflight, catalog=changed))
        changed = deepcopy(catalog)
        changed[first_query][0]["description"] = "Changed selection, 500 g"
        with self.assertRaisesRegex(ValueError, "selected package description changed"):
            self.step("observe", **self.reads(preflight, catalog=changed))
        write = self.step("observe", **self.reads(preflight, catalog=catalog))
        self.assertEqual({op["productId"]: op["quantity"] for op in write["hosted_request"]["arguments"]["operations"]},
                         dict.fromkeys(choices.values(), 2))
        applied = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual(applied["status"], "applied")
        checkout = cart.hosted_oda_delivery.checkout
        expected = checkout.products(filled)
        actual = [{"product_id": row["product_id"], "title": row["name"], "subtitle": row["description"],
                   "quantity": row["quantity"]} for row in expected]
        self.assertTrue(checkout.checkout_rows_match(expected, actual[::-1]))
        self.assertFalse(checkout.checkout_rows_match(expected, actual[:-1]))
        self.identifier = str(uuid.uuid4())
        existing = self.begin("keep", preserve_existing=True)
        self.step("observe_menu_search", **self.reads(existing, catalog=catalog, data=filled))
        covered = self.step("select_menu", choices=choices)
        self.assertEqual(covered["quote"]["additional_package_count"], 0)

    def test_hosted_tomato_and_rice_search_overflow_keeps_original_window_through_reprice(self):
        rows = self.planning["menu"]["dishes"][0]["shopping_requirements"]
        rows[0]["item"], rows[1]["item"] = "Hermetiske tomater", "Jasminris"
        install.write_json(self.planning_file, self.planning)
        context = menu.menu_source(self.planning, str(self.home))
        self.source = context["binding"]
        queries = ["hermetiske tomater", "jasminris"]
        catalog = {query: [{"id": start + i, "name": f"Synthetic {query} {i}", "description": size,
                            "price": price, "availability": {"isAvailable": True}}
                           for i in range(n)]
                   for query, start, n, size, price in ((queries[0], 2000, 6, "400 g", "12.90"),
                                                        (queries[1], 4000, 12, "1 kg", "21.50"))}
        # The same SKU can legitimately appear in different query groups in one reply.
        catalog["jasminris"][5] = deepcopy(catalog["hermetiske tomater"][0])
        selected = [row["requirement_id"] for row in context["requirements"]]
        choices = {row["requirement_id"]: 2000 if row["item"] == "Hermetiske tomater" else 4004
                   for row in context["requirements"]}
        baseline = cart_data({OATS: 2})

        def search(frame, products):
            facts = self.reads(frame, catalog=products, data=baseline)
            self.assertEqual(facts["catalog_arguments"], {"queries": queries, "size": 5, "page": 1})
            for group in facts["catalog"]["result"]:
                group["hasMore"] = True
            return facts

        first = self.begin("keep", preserve_existing=True, selected_requirement_ids=selected)
        def check_contradictions(action, frame):
            for change in ({"price": "99.99"}, {"availability": {"isAvailable": False}},
                           {"description": "900 g"}, {"name": "Different tomatoes"}):
                conflicting = deepcopy(catalog)
                conflicting["jasminris"][5].update(change)
                with self.subTest(action=action, change=change), self.assertRaisesRegex(
                        HouseholdError, "conflicting observations for the same product across search queries"):
                    self.step(action, **search(frame, conflicting))

        check_contradictions("observe_menu_search", first)
        initial = search(first, catalog)
        self.assertEqual([batch["query"] for batch in initial["catalog"]["result"]], queries[::-1])
        raw = deepcopy(initial["catalog"])
        found = self.step("observe_menu_search", **initial)
        self.assertEqual(initial["catalog"], raw)
        for row in found["candidates"]:
            ids = [product["product_id"] for product in row["products"]]
            self.assertEqual(ids, [product["id"] for product in catalog[row["ingredient"].lower()][:5]])
            self.assertTrue(row["has_more"])
        rice_id = next(ref for ref, sku in choices.items() if sku == 4004)
        for label, sku in (("outside the rice window", 4006), ("only in the tomato window", 2001)):
            with self.subTest(choice=label), self.assertRaisesRegex(ValueError, "approved_candidate_scope_changed"):
                self.step("select_menu", choices={**choices, rice_id: sku})
        review = self.step("select_menu", choices=choices)
        self.assertEqual({row["product_id"] for row in review["quote"]["items"]}, {2000, 4004})
        verify = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(verify, data=baseline))
        fresh = self.step("add")
        check_contradictions("observe", fresh)
        moved = deepcopy(catalog)
        moved[queries[1]][4], moved[queries[1]][5] = moved[queries[1]][5], moved[queries[1]][4]
        with self.assertRaisesRegex(ValueError, "approved_candidate_scope_changed"):
            self.step("observe", **search(fresh, moved))
        changed_price = deepcopy(catalog)
        changed_price[queries[1]][4]["price"] = "21.51"
        with self.assertRaisesRegex(ValueError, "price changed"):
            self.step("observe", **search(fresh, changed_price))
        invalid_choice = deepcopy(catalog)
        invalid_choice[queries[1]][4]["name"] = ""
        with self.assertRaisesRegex(HouseholdError, "product observation text is invalid") as failure:
            self.step("observe", **search(fresh, invalid_choice))
        self.assertFalse(hasattr(failure.exception, "observations"))
        self.assertFalse(self.step("status")["dispatch"])
        valid = search(fresh, catalog)
        valid["catalog"]["result"].reverse()
        confirmed = self.step("observe", **valid)
        self.assertCountEqual(confirmed["hosted_request"]["arguments"]["operations"],
                              [{"productId": 2000, "quantity": 2}, {"productId": 4004, "quantity": 1}])

    def test_oda_27_menu_checks_hidden_rows_across_queries_and_omits_history(self):
        reading = self.reads(self.begin())
        first, second = reading["catalog"]["result"][:2]
        for batch in (first, second):
            batch["has_more"] = batch.pop("hasMore")
            batch["products"][0]["previously_bought"] = True
        rows = second["products"]
        rows.extend({**rows[0], "id": i + 1000000} for i in range(20))
        rows.append({**first["products"][0], "name": "Changed"})
        with self.assertRaisesRegex(HouseholdError, "across search queries"):
            self.step("observe_menu_search", **reading)
        rows[-1] = {**first["products"][0], "previously_bought": False}
        menu_view = self.step("observe_menu_search", **reading)
        self.assertNotIn("previously", str(menu_view))
        self.assertNotIn("previously", (self.registry / "ledger.json").read_text())

    def test_hosted_product_overflow_validates_entire_reply_and_preserves_duplicate_positions(self):
        arguments = {"queries": ["jasminris"], "page": 1, "size": 5}
        seen = cart.now().isoformat()
        example = {"id": 1, "name": "Synthetic rice", "description": "1 kg", "price": "21.50"}

        def product_rows(ids):
            return [{**example, "id": identity} for identity in ids]

        def view(rows, **fields):
            batch = {"query": "jasminris", "hasMore": False, "products": rows, **fields}
            return hosted_oda.product_search_views({"result": [batch]}, arguments, seen)["jasminris"]

        rows = product_rows([1, 1, 2, 3, 4, 5])
        projected = view(rows)
        self.assertEqual([product["product_id"] for product in projected["products"]], [1, 2, 3, 4])
        scope = projected["scope"]
        self.assertEqual((scope["requested_size"], scope["provider_returned"], scope["returned"]), (5, 6, 4))
        self.assertEqual((scope["provider_has_more"], scope["truncated"], scope["has_more"]), (False, True, True))
        self.assertTrue(view(product_rows([1] * 6))["scope"]["has_more"])
        self.assertFalse(view(rows[:5])["scope"]["has_more"])
        self.assertEqual(view(product_rows(range(1, 21)))["scope"]["provider_returned"], 20)
        with self.assertRaisesRegex(HouseholdError, "more than 20 products for one query"):
            view(product_rows(range(1, 22)))
        for fields in ({"price": "21.51"}, {"name": "Different rice"}, {"availability": False}):
            with self.subTest(fields=fields), self.assertRaisesRegex(HouseholdError, "conflicting duplicate product ids"):
                view([*rows, {**example, **fields}])
        for token in ({"error": {}}, {"isError": True}):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "successful structured Oda product search"):
                view([*rows, {**example, "id": 8, **token}])
            with self.assertRaisesRegex(ValueError, "successful structured Oda product search"):
                view(rows, **token)
        with self.assertRaisesRegex(HouseholdError, "product observation text is invalid"):
            view([*rows, {**example, "id": 8, "name": ""}])
        with self.assertRaisesRegex(ValueError, "display contains control text"):
            view([*rows, {**example, "id": 8, "brand": "a\x00b"}])
        with self.assertRaisesRegex(HouseholdError, "Product search batch query changed"):
            view(rows, query="Jasminris")
        with self.assertRaisesRegex(HouseholdError, "Product search result changed"):
            view(rows, hasMore=None)
        with self.assertRaisesRegex(HouseholdError, "Product search result changed"):
            hosted_oda.product_search_views({"result": [{"query": "jasminris", "products": rows}]}, arguments, seen)
        other = {"query": "rice", "products": rows, "hasMore": False}
        two = {**arguments, "queries": ["jasminris", "rice"]}
        for groups, message in (([other, other], "batch query changed"), ([other], "batch scope changed")):
            with self.subTest(groups=len(groups)), self.assertRaisesRegex(HouseholdError, message):
                hosted_oda.product_search_views({"result": groups}, two, seen)

    def test_preflight_approves_unchanged_quote_across_independent_search_changes(self):
        baseline = cart_data({TOMATO: 2, PASTA: 1, OATS: 2})

        def search(frame):
            reply = self.reads(frame, data=baseline)
            for group in reply["catalog"]["result"]:
                chosen, = group["products"]
                group["products"].extend({**chosen, "id": chosen["id"] * 100 + i} for i in range(1, 12))
                group["hasMore"] = True
            return reply

        for change in ("suffix", "exact_size", "has_more", "listed_order", "other_price"):
            with self.subTest(change=change):
                self.identifier = str(uuid.uuid4())
                first = self.begin("keep", preserve_existing=True)
                found = self.step("observe_menu_search", **search(first))
                self.assertTrue(all(row["has_more"] for row in found["candidates"]))
                review = self.step("select_menu", choices=self.choices)
                verify = self.step("approve_menu", review_digest=review["review_digest"])
                self.step("observe", **self.reads(verify, data=baseline))
                fresh = search(self.step("add"))
                for group in fresh["catalog"]["result"]:
                    products = group["products"]
                    if change == "suffix":
                        products[5:] = products[5:][::-1]
                        products[6]["price"] = "47.00"
                    elif change == "exact_size":
                        del products[5:]
                    elif change == "has_more":
                        del products[5:]
                        group["hasMore"] = False
                    elif change == "listed_order":
                        products[:5] = products[:5][::-1]
                    elif change == "other_price":
                        products[2]["price"] = "33.33"
                ending = self.step("observe", **fresh)
                self.assertEqual((ending["status"], ending["dispatch"]), ("unchanged", False))
                self.assertEqual(ending["quote"], review["quote"])

    def test_drained_weight_requires_an_explicit_pack_estimate_in_the_review(self):
        self.planning["menu"]["dishes"][0]["shopping_requirements"][0]["item"] = "Tomater, avrent"
        install.write_json(self.planning_file, self.planning)
        context = menu.menu_source(self.planning, str(self.home))
        self.source = context["binding"]
        found = self.step("observe_menu_search", **self.reads(self.begin("keep")))
        choices = {row["requirement_id"]: row["products"][0]["product_id"] for row in found["candidates"]}
        ref = next(key for key, value in choices.items() if value == TOMATO)
        with self.assertRaisesRegex(ValueError, "packages"):
            self.step("select_menu", choices=choices)
        estimate = {"product_id": TOMATO, "package_count": 3, "quantity_basis": "Allow for liquid discarded from each tin"}
        pasta_ref = next(key for key, value in choices.items() if value == PASTA)
        with self.assertRaisesRegex(ValueError, "exact count"):
            self.step("select_menu", choices={ref: estimate, pasta_ref: {**estimate, "product_id": PASTA}})
        quote = self.step("select_menu", choices={**choices, ref: estimate})
        row = next(row for row in quote["quote"]["items"] if row["requirement_id"] == ref)
        self.assertEqual((row["package_count"], row["coverage_status"], row["coverage"]), (3, "practical_estimate", None))
        self.assertEqual(row["quantity_basis"], estimate["quantity_basis"])
        with self.assertRaisesRegex(ValueError, "packages"):
            self.step("select_menu", choices={**choices, ref: {**estimate, "package_count": 1}})
        baseline = self.step("approve_menu", review_digest=quote["review_digest"])
        self.step("observe", **self.reads(baseline))
        write = self.step("observe", **self.reads(self.step("add")))
        self.assertIn({"productId": TOMATO, "quantity": 3}, write["hosted_request"]["arguments"]["operations"])
        filled = cart_data({TOMATO: 3, PASTA: 1})
        readback = self.ack(write, filled)
        self.step("defer")
        legacy = self.root / "old"
        legacy.mkdir()
        (legacy / "hosted_oda_menu.py").touch()
        with self.assertRaisesRegex(ValueError, "weekly Oda review"):
            cart.require_idle(self.state, target_program=legacy)
        cart.require_idle(self.state, target_program=Path(cart.__file__).parent)
        self.assertEqual(self.step("observe", **self.reads(readback, data=filled))["status"], "applied")
        original, self.identifier = self.identifier, str(uuid.uuid4())
        check = self.step("restore_menu", applied_operation_id=original)
        inverse = self.step("observe", **self.reads(check, data=filled))
        self.assertIn({"productId": TOMATO, "quantity": -3}, inverse["hosted_request"]["arguments"]["operations"])
        restored = self.step("observe", **self.reads(self.ack(inverse, cart_data())))
        self.assertTrue(restored["restoration_amounts_match"])

    def test_uneven_last_batch_without_existing_cart_and_weekly_bounds(self):
        rows = self.planning["menu"]["dishes"][0]["shopping_requirements"]
        rows.extend({"item": f"Fixture grain {i}", "quantity": 50, "unit": "g", "scalable": True} for i in range(7))
        install.write_json(self.planning_file, self.planning)
        self.source = menu.menu_source(self.planning, str(self.home))["binding"]
        frame = self.begin()
        self.assertEqual([tool["tool"] for tool in frame["hosted_request"]["tools"]],
                         ["get_delivery_addresses", "product_search", "product_search"])
        reading = self.reads(frame)
        self.assertEqual([len(args["queries"]) for args in reading["catalog_arguments"]], [8, 1])
        self.assertEqual(len(self.step("observe_menu_search", **reading)["candidates"]), 9)
        rows.extend({"item": f"Other grain {i}", "quantity": 50, "unit": "g", "scalable": True} for i in range(56))
        with self.assertRaisesRegex(ValueError, "too large"):
            menu.menu_source(self.planning, str(self.home))

    def ack(self, write, data):
        frame = write["hosted_request"]
        return self.step("acknowledge", **{key: frame[key] for key in ("frame_id", "plugin_id", "tool", "arguments")},
                         dispatched_at=frame["issued_at"], observed_at=cart.now().isoformat(),
                         result_source="original_attached_mutation_response", is_error=False, invocation_id=None, cart=data)

    def prepare(self, mode="restore"):
        found = self.step("observe_menu_search", **self.reads(self.begin(mode)))
        self.assertEqual(found["status"], "menu_choices")
        self.assertEqual(len(found["candidates"]), 2)
        return self.step("select_menu", choices=self.choices)

    def pre_add(self, mode="restore"):
        review = self.prepare(mode)
        baseline = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(baseline))
        return self.step("add")

    def review_existing(self, baseline):
        first = self.begin("keep", preserve_existing=True)
        self.assertEqual([tool["tool"] for tool in first["hosted_request"]["tools"]],
                         ["get_delivery_addresses", "product_search", "get_cart"])
        self.step("observe_menu_search", **self.reads(first, data=baseline))
        return self.step("select_menu", choices=self.choices)

    def test_selected_ingredient_uses_saved_amount_cart_credit_and_exact_linked_undo(self):
        self.planning["menu"]["dishes"][0]["shopping_requirements"].append(
            {"item": "Havregryn", "quantity": 75, "unit": "g", "scalable": True})
        self.planning["menu"]["salads"].append({"shopping_requirements": [
            {"item": "Hakkede tomater", "quantity": 100, "unit": "g", "scalable": True}]})
        install.write_json(self.planning_file, self.planning)
        original = self.planning_file.read_bytes()
        self.source = menu.menu_source(self.planning, str(self.home))["binding"]
        listed = build_list(self.planning)
        tomato = next(row for row in listed["items"] if row["item"] == "Hakkede tomater")
        oats = next(row["id"] for row in listed["items"] if row["item"] == "Havregryn")
        selected = sorted(self.choices)
        self.assertEqual(len(tomato["sources"]), 2)
        baseline = cart_data({TOMATO: 1, OATS: 2})
        filled = cart_data({TOMATO: 2, PASTA: 1, OATS: 2})
        request = {"preserve_existing": True, "selected_requirement_ids": selected}
        first = self.begin("keep", **request)
        self.assertEqual(first["selected_requirement_ids"], selected)
        with self.assertRaisesRegex(ValueError, "different saved menu"):
            self.begin("keep", preserve_existing=True)
        observed = self.reads(first, data=baseline)
        self.assertEqual(len(observed["catalog_arguments"]["queries"]), 2)
        candidates = self.step("observe_menu_search", **observed)
        self.assertEqual(sorted(row["requirement_id"] for row in candidates["candidates"]), selected)
        with self.assertRaisesRegex(ValueError, "each measured requirement"):
            self.step("select_menu", choices={**self.choices, oats: OATS})
        review = self.step("select_menu", choices=self.choices)
        quote = review["quote"]
        row = next(row for row in quote["items"] if row["product_id"] == TOMATO)
        self.assertEqual((quote["shopping_scope"], quote["selected_requirement_ids"]), ("selected_ingredients", selected))
        self.assertEqual(quote["selection_summary"]["excluded_measured_rows"], 1)
        self.assertEqual(row["required"], {"numerator": 660, "denominator": 1})
        self.assertEqual((row["package_count"], row["additional_package_count"], row["additional_merchandise_ore"]),
                         (2, 1, TOMATO_PRICE))
        self.assertTrue(all(row["requirement_id"] in selected for row in quote["unanswered_stock"]))
        with self.assertRaisesRegex(ValueError, "exact Oda menu"):
            self.step("approve_menu", review_digest="incorrect")
        verifying = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(verifying, data=baseline))
        preflight = self.step("add")
        # A change to an unselected ingredient still invalidates the full list reference.
        self.planning["menu"]["dishes"][0]["shopping_requirements"][2]["quantity"] += 1
        install.write_json(self.planning_file, self.planning)
        with self.assertRaisesRegex(ValueError, "shopping list, stock or household profile changed"):
            self.step("observe", **self.reads(preflight, data=baseline))
        self.planning["menu"]["dishes"][0]["shopping_requirements"][2]["quantity"] -= 1
        self.planning["menu_ingredient_decisions"]["decisions"].append({
            "source": {"collection": "dishes", "recipe_index": 0, "ingredient_index": 1}, "action": "have_all"})
        install.write_json(self.planning_file, self.planning)
        with self.assertRaisesRegex(ValueError, "shopping list, stock or household profile changed"):
            self.step("observe", **self.reads(preflight, data=baseline))
        self.assertFalse(self.step("status")["dispatch"])
        self.planning_file.write_bytes(original)
        write = self.step("observe", **self.reads(preflight, data=baseline))
        self.assertCountEqual(write["hosted_request"]["arguments"]["operations"],
                              [{"productId": TOMATO, "quantity": 1}, {"productId": PASTA, "quantity": 1}])
        applied = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual((applied["status"], applied["selected_requirement_ids"]), ("applied", selected))
        self.assertEqual(self.begin("keep", **request), applied)
        self.assertEqual(self.planning_file.read_bytes(), original)
        path = self.registry / (self.identifier + ".json")
        receipt = install.bounded_json(path)
        original_id, self.identifier = self.identifier, str(uuid.uuid4())
        install.write_json(path, {**receipt, "menu": {**receipt["menu"], "selected_requirement_ids": [oats]}})
        with self.assertRaisesRegex(ValueError, "receipt is invalid"):
            self.step("restore_menu", applied_operation_id=original_id)
        install.write_json(path, receipt)
        undo = self.step("restore_menu", applied_operation_id=original_id)
        self.assertEqual(undo["selected_requirement_ids"], selected)
        inverse = self.step("observe", **self.reads(undo, data=filled))
        self.assertCountEqual(inverse["hosted_request"]["arguments"]["operations"],
                              [{"productId": TOMATO, "quantity": -1}, {"productId": PASTA, "quantity": -1}])
        restored = self.step("observe", **self.reads(self.ack(inverse, baseline), data=baseline))
        self.assertTrue(restored["restoration_amounts_match"] and restored["restored_lines_match"])

    def test_selection_rejects_invalid_rows_and_distinguishes_explicit_scope_on_replay(self):
        selected = list(self.choices)
        for ids in (None, [], [selected[0]] * 2, ["extra:tomatoes"], ["unresolved:abc"], [17],
                    "req:" + "a" * 24, ["req:" + "0" * 24], selected * 33):
            with self.subTest(ids=ids), self.assertRaises((ValueError, HouseholdError)):
                self.begin(selected_requirement_ids=ids)
        first = self.begin(selected_requirement_ids=selected)
        for replay in (selected, selected[::-1]):
            self.assertEqual(self.begin(selected_requirement_ids=replay)["selected_requirement_ids"], sorted(selected))
        with self.assertRaisesRegex(ValueError, "different saved menu"):
            self.begin()
        self.assertIn("hosted_request", first)
        self.step("abort")
        with self.assertRaisesRegex(ValueError, "different saved menu"):
            self.begin(selected_requirement_ids=selected[:1])

    def test_compare_selected_measured_rows_with_unresolved_and_stocked_rows_in_a_large_menu(self):
        rows = self.planning["menu"]["dishes"][0]["shopping_requirements"]
        rows.extend({"item": f"Fixture grain {i}", "quantity": 20, "unit": "g", "scalable": True} for i in range(65))
        rows.append({"item": "Spagetti"})
        self.planning["menu_ingredient_decisions"]["decisions"] = [{
            "source": {"collection": "dishes", "recipe_index": 0, "ingredient_index": 0},
            "action": "have_all"}]
        install.write_json(self.planning_file, self.planning)
        current = build_list(self.planning)
        pasta = next(row["id"] for row in current["items"] if row["item"] == "Spagetti")
        tomato = next(ref for ref, sku in self.choices.items() if sku == TOMATO)
        request = {"mode": "compare", "menu_ref": current["menu_ref"], "list_ref": current["list_ref"],
                   "stock_ref": current["stock_check"]["stock_ref"], "planning_home": str(self.home),
                   "authorized_addresses": self.addresses}
        with self.assertRaisesRegex(ValueError, "missing amounts or units"):
            self.step("begin_menu", **request)
        with self.assertRaisesRegex(HouseholdError, "current measured"):
            self.step("begin_menu", **request, selected_requirement_ids=[tomato])
        first = self.step("begin_menu", **request, selected_requirement_ids=[pasta])
        existing = cart_data({TOMATO: 2, OATS: 3}, grouped=True)
        existing["deliverySlot"] = {"id": 7}
        self.step("observe_menu_search", **self.reads(first, data=existing))
        compared = self.step("select_menu", choices={pasta: PASTA})
        quote = compared["quote"]
        self.assertEqual(compared["cart_evidence_scope"], "selected_ingredients_cart_comparison")
        self.assertTrue(compared["delivery_slot_selected"])
        self.assertFalse(compared["dispatch"])
        self.assertEqual(quote["selection_summary"], {"selected_measured_rows": 1, "excluded_measured_rows": 65,
                                                     "excluded_unmeasured_rows": 1, "excluded_extra_rows": 0})
        self.assertEqual([r["requirement_id"] for r in quote["unanswered_stock"]], [pasta])
        self.assertEqual({r["product_id"] for r in quote["other_cart_items"]}, {TOMATO, OATS})
        old_modes = {k: v for k, v in cart.MENU_MODES.items() if not k.startswith("selected_")}
        with patch.dict(cart.MENU_MODES, old_modes, clear=True), self.assertRaisesRegex(ValueError, "menu journal is invalid"):
            self.step("begin_menu", **request)

    def test_registered_planning_reader_rechecks_lineage_after_a_failed_read(self):
        identity = {"home": str(self.home)}
        with (patch.object(menu, "planning_household", side_effect=lambda *_: nullcontext(({}, {}, self.planning))),
              patch.object(menu, "planning_identity", return_value=identity),
              patch.object(menu, "verify_planning_lineage", side_effect=ValueError("bad lineage")) as verify,
              menu.registered_source(identity)):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "bad lineage"), menu.source(str(self.home), None):
                    self.fail("read an unverified planning state")
        self.assertEqual(verify.call_count, 2)

    def test_compare_reserved_grouped_cart_reports_coverage_and_preserves_delivery(self):
        request = {**{key: self.source[key] for key in ("menu_ref", "list_ref", "stock_ref")},
                   "planning_home": str(self.home), "mode": "compare", "authorized_addresses": self.addresses}
        first = self.step("begin_menu", **request)
        self.assertEqual([tool["tool"] for tool in first["hosted_request"]["tools"]],
                         ["get_delivery_addresses", "product_search", "get_cart"])
        data = cart_data({TOMATO: 2, OATS: 2}, grouped=True)
        tomato, oats = data["groups"][0]["items"]
        one = {**tomato, "quantity": 1, "totalGrossAmount": amount(TOMATO_PRICE)}
        data["groups"][0]["items"] = [one, oats]
        equivalent = deepcopy(one)
        equivalent["product"]["price"] = str(Decimal(one["product"]["price"]).normalize())
        data["groups"].append({"items": [equivalent]})
        data["deliverySlot"] = {"id": 3, "name": "Monday"}
        for key in ("price", "description"):
            conflict = deepcopy(data)
            conflict["groups"][1]["items"][0]["product"][key] = "15.00" if key == "price" else "different"
            with self.assertRaisesRegex(ValueError, "inconsistent observations"):
                self.step("observe_menu_search", **self.reads(first, data=conflict))
        original = deepcopy(data)
        self.step("observe_menu_search", **self.reads(first, data=data))
        result = self.step("select_menu", choices=self.choices)
        self.assertEqual(result["cart_evidence_scope"], "menu_cart_comparison")
        self.assertFalse(result["dispatch"])
        self.assertNotIn("review_digest", result)
        self.assertTrue(result["delivery_slot_selected"])
        quote = result["quote"]
        self.assertEqual(quote["additional_merchandise_ore"], PASTA_PRICE)
        self.assertEqual([(row["product_id"], row["quantity"]) for row in quote["other_cart_items"]], [(OATS, 2)])
        self.assertEqual(data, original)
        self.assertEqual(self.step("begin_menu", **request), result)
        for action, fields in (("add", {}), ("approve_menu", {"review_digest": "invented"})):
            with self.assertRaises(ValueError):
                self.step(action, **fields)
        with self.assertRaisesRegex(ValueError, "different saved menu"):
            self.begin("keep", preserve_existing=True)
        original_id = self.identifier
        self.identifier = str(uuid.uuid4())
        with self.assertRaises(ValueError):
            self.step("restore_menu", applied_operation_id=original_id)
        write_mode = self.begin("keep", preserve_existing=True)
        with self.assertRaisesRegex(ValueError, "unreserved"):
            self.step("observe_menu_search", **self.reads(write_mode, data=data))

    def test_comparison_keeps_cart_line_price_and_quotes_only_missing_packages_at_search_price(self):
        data = cart_data({TOMATO: 1}, tomato_price=TOMATO_PRICE - 20)
        del data["groups"][0]["items"][0]["product"]["price"]
        baseline_subtotal = TOMATO_PRICE
        data["totalBreakdown"].update(subtotal=amount(baseline_subtotal), productDiscounts="-0.20")
        first = self.step("begin_menu", **{key: self.source[key] for key in ("menu_ref", "list_ref", "stock_ref")},
                          planning_home=str(self.home), mode="compare", authorized_addresses=self.addresses)
        self.step("observe_menu_search", **self.reads(first, data=data))
        quote = self.step("select_menu", choices=self.choices)["quote"]
        self.assertEqual(quote["additional_merchandise_ore"], TOMATO_PRICE + PASTA_PRICE)
        self.assertEqual(quote["cart_line_sum_ore"], TOMATO_PRICE - 20)
        self.assertEqual(quote["resulting_merchandise_ore"], baseline_subtotal + TOMATO_PRICE + PASTA_PRICE)

    def pre_add_existing(self, baseline):
        review = self.review_existing(baseline)
        fresh = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(fresh, data=baseline))
        return self.step("add")

    def apply_existing(self):
        baseline = cart_data({TOMATO: 1, OATS: 2})
        precheck = self.pre_add_existing(baseline)
        write = self.step("observe", **self.reads(precheck, data=baseline))
        filled = cart_data({TOMATO: 2, OATS: 2, PASTA: 1})
        applied = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual(applied["status"], "applied")
        return write, baseline, filled

    def test_old_unknown_baseline_package_reopens_only_for_identical_retailer_details(self):
        between = "8x125g, Boil-in-bag, 1 kg"
        prefix = "Boil-in-bag 8x125g, 1 kg"
        baseline = cart_data({OATS: 1})
        filled = cart_data({OATS: 1, PASTA: 1})
        for data in (baseline, filled):
            data["groups"][0]["items"][0]["product"].update(name="Synthetic jasmine rice", description=between)
        pasta = next(key for key, sku in self.choices.items() if sku == PASTA)
        parser = menu.parse_package

        def old_parser(label, **kwargs):
            return None if label == between else parser(label, **kwargs)

        with patch.object(menu, "parse_package", side_effect=old_parser):
            first = self.begin("keep", preserve_existing=True, selected_requirement_ids=[pasta])
            self.step("observe_menu_search", **self.reads(first, data=baseline))
            review = self.step("select_menu", choices={pasta: PASTA})
            checking = self.step("approve_menu", review_digest=review["review_digest"])
            self.step("observe", **self.reads(checking, data=baseline))
            write = self.step("observe", **self.reads(self.step("add"), data=baseline))
            applied = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
            self.assertEqual(applied["status"], "applied")
        original = self.identifier
        path = self.registry / (original + ".json")
        saved = path.read_bytes()
        self.assertEqual(menu.cart_snapshot(filled)["lines"][str(OATS)]["package"]["item_count"], 8)
        self.identifier = str(uuid.uuid4())
        checking = self.step("restore_menu", applied_operation_id=original)
        changed = deepcopy(filled)
        changed["groups"][0]["items"][0]["product"]["description"] = prefix
        with self.assertRaisesRegex(ValueError, "cart changed since the applied menu receipt"):
            self.step("observe", **self.reads(checking, data=changed))
        inverse = self.step("observe", **self.reads(checking, data=filled))
        self.assertEqual(inverse["hosted_request"]["arguments"]["operations"], [{"productId": PASTA, "quantity": -1}])
        verified = self.step("observe", **self.reads(self.ack(inverse, baseline), data=baseline))
        self.assertTrue(verified["restoration_amounts_match"] and verified["restored_lines_match"])
        self.assertEqual(path.read_bytes(), saved)

    def test_oda_subtitle_packaging_exclusion_still_blocks_at_reprice(self):
        self.planning["profile"]["diet"] = {"rules": [{"kind": "never_buy", "term": "boil-in-bag produkter"}]}
        self.planning["menu"]["dishes"][0]["shopping_requirements"] = [
            {"item": "Jasminris", "quantity": 125, "unit": "g", "scalable": True}]
        self.planning.pop("menu_ingredient_decisions")
        install.write_json(self.planning_file, self.planning)
        self.source = menu.menu_source(self.planning, str(self.home))["binding"]
        rice = {"id": 8812, "name": "Synthetic jasmine rice", "description": "8x125g, 1 kg",
                "price": "21.50", "availability": {"isAvailable": True}}
        catalog = {"jasminris": [rice]}
        found = self.step("observe_menu_search", **self.reads(self.begin("keep"), catalog=catalog))
        target, = found["candidates"]
        review = self.step("select_menu", choices={target["requirement_id"]: rice["id"]})
        checking = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(checking))
        preflight = self.step("add")
        for description in ("8x125g, Boil-in-bag, 1 kg", "Boil-in-bag 8x125g, 1 kg"):
            with self.subTest(description=description), self.assertRaisesRegex(ValueError, "dietary_conflict_no_compatible_candidate"):
                self.step("observe", **self.reads(preflight, catalog={"jasminris": [{**rice, "description": description}]}))
        self.assertFalse(self.step("status")["dispatch"])

    def test_optional_product_thumbnail_preserves_search_and_cart_review(self):
        reads = self.reads(self.begin())
        catalog = reads["catalog"]
        arguments = reads["catalog_arguments"]
        observed_at = reads["products_observed_at"]
        original_search = deepcopy(hosted_oda.product_search_views(catalog, arguments, observed_at))
        basket = cart_data({PASTA: 2})
        original_cart = deepcopy(menu.cart_snapshot(basket))
        for thumbnail in (None, "https://example.invalid/pasta.jpg"):
            with self.subTest(thumbnail=thumbnail):
                for batch in catalog["result"]:
                    batch["products"][0]["thumbnailUrl"] = thumbnail
                basket["groups"][0]["items"][0]["product"]["thumbnailUrl"] = thumbnail
                self.assertEqual(hosted_oda.product_search_views(catalog, arguments, observed_at), original_search)
                self.assertEqual(menu.cart_snapshot(basket), original_cart)

    def test_verified_menu_cart_round_trip_preserves_prior_receipt_and_planning_state(self):
        saved = self.planning_file.read_bytes()
        menu_id, older_id = self.identifier, str(uuid.uuid4())
        self.identifier = older_id
        self.step("begin", product_id=345, isolated_new_cart=True, authorized_addresses=self.addresses)
        self.step("abort")
        self.identifier = menu_id
        pre_add = self.pre_add()
        quote = self.step("status")["quote"]
        by_product = {row["product_id"]: row for row in quote["items"]}
        self.assertEqual(by_product[TOMATO]["required"], {"numerator": 560, "denominator": 1})
        self.assertEqual(by_product[TOMATO]["package_count"], 2)
        self.assertEqual(by_product[PASTA]["package_count"], 1)
        self.assertEqual(quote["merchandise_ore"], 4730)
        self.assertEqual([row["item"] for row in quote["unanswered_stock"]], ["Spagetti"])
        write = self.step("observe", **self.reads(pre_add))
        self.assertTrue(write["dispatch"])
        self.assertEqual({row["productId"]: row["quantity"] for row in write["hosted_request"]["arguments"]["operations"]},
                         {TOMATO: 2, PASTA: 1})
        self.assertFalse(self.step("status")["dispatch"])
        self.assertNotIn("hosted_request", self.begin())
        with self.assertRaisesRegex(ValueError, "no original read frame"):
            self.step("observe", **self.reads(pre_add))
        filled = cart_data({TOMATO: 2, PASTA: 1})
        readback = self.ack(write, filled)
        added = self.step("observe", **self.reads(readback, data=filled))
        self.assertTrue(added["add_reply_prices"]["matches_review"])
        self.assertEqual(added["cart_review"]["breakdown_ore"]["subtotal"], 4730)
        self.assertTrue(added["cart_review"]["matches_review"])
        before_remove = self.step("remove")
        with self.assertRaisesRegex(ValueError, "grouped"):
            self.step("observe", **self.reads(before_remove, data=cart_data({TOMATO: 2, PASTA: 1}, grouped=True)))
        removal = self.step("observe", **self.reads(before_remove, data=filled))
        self.assertEqual({row["productId"]: row["quantity"] for row in removal["hosted_request"]["arguments"]["operations"]},
                         {TOMATO: -2, PASTA: -1})
        restored = self.step("observe", **self.reads(self.ack(removal, cart_data())))
        self.assertEqual(restored["status"], "restored")
        self.assertTrue(restored["add_acknowledged"] and restored["remove_acknowledged"])
        self.assertTrue(restored["restoration_amounts_match"])
        self.assertEqual(self.planning_file.read_bytes(), saved)
        self.assertIsNone(install.bounded_json(self.registry / "ledger.json")["current"])
        self.identifier = older_id
        self.assertEqual(self.step("status")["status"], "aborted")

    def test_source_review_and_prices_must_match_before_dispatch(self):
        with self.assertRaisesRegex(ValueError, "current menu, shopping list and stock"):
            self.begin(stock_ref="stale")
        result = self.prepare()
        with self.assertRaisesRegex(ValueError, "exact Oda menu"):
            self.step("approve_menu", review_digest="other")
        self.step("observe", **self.reads(self.step("approve_menu", review_digest=result["review_digest"])))
        pre_add = self.step("add")
        with self.assertRaisesRegex(ValueError, "merchandise price changed") as changed:
            self.step("observe", **self.reads(pre_add, price=TOMATO_PRICE + 1))
        self.assertIn(f"{TOMATO_PRICE} → {TOMATO_PRICE + 1} øre per package", str(changed.exception))
        self.planning["profile"]["household"] = "Edited profile"
        install.write_json(self.planning_file, self.planning)
        with self.assertRaisesRegex(ValueError, "household profile changed"):
            self.step("observe", **self.reads(pre_add))
        self.assertFalse(self.step("status")["dispatch"])
        self.assertEqual(self.step("abort")["status"], "aborted")

    def test_native_search_is_bound_to_success_and_exact_paging(self):
        reading = self.reads(self.begin())
        with self.assertRaisesRegex(ValueError, "original hosted Oda product search"):
            self.step("observe_menu_search", **{**reading, "catalog_arguments": {**reading["catalog_arguments"], "page": 2}})
        with self.assertRaisesRegex(ValueError, "successful structured Oda"):
            self.step("observe_menu_search", **{**reading, "catalog": {**reading["catalog"], "isError": True}})
        self.assertEqual(self.step("status")["status"], "menu_search")

    def test_unapproved_original_reply_is_fenced_and_never_authorizes_cleanup(self):
        write = self.step("observe", **self.reads(self.pre_add()))
        wrong = self.ack(write, cart_data({TOMATO: 3}))
        self.assertEqual(wrong["status"], "add_response_unverified")
        for action in ("add", "remove", "abort"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.step(action)
        observed = self.step("observe_recovery", **self.reads(self.step("recheck"), data=cart_data()))
        self.assertEqual(observed["status"], "add_response_unverified")
        self.assertFalse(observed["dispatch"])
        self.assertTrue(self.step("defer")["maintenance_deferred"])
        program = self.root / "rollback-program"
        program.mkdir()
        with self.assertRaisesRegex(ValueError, "target program cannot read"):
            cart.require_idle(self.state, target_program=program)
        (program / "hosted_oda_menu.py").touch()
        cart.require_idle(self.state, target_program=program)
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "original.*owns"):
            self.begin()

    def test_invalid_planning_manifest_fails_before_an_operation_is_created(self):
        install.write_json(self.home / "runtime.json", {"home": str(self.home), "code_root": None})
        with self.assertRaisesRegex(ValueError, "manifest is invalid"):
            self.begin()
        self.assertIsNone(install.bounded_json(self.registry / "ledger.json")["current"])

    def test_proven_partial_cart_can_restore_only_verified_subset(self):
        write = self.step("observe", **self.reads(self.pre_add()))
        partial = cart_data({TOMATO: 1})
        reading = self.ack(write, partial)
        self.assertEqual(reading["partial_add_quantities"], {str(TOMATO): 1})
        with self.assertRaisesRegex(ValueError, "does not allow"):
            self.step("remove")
        with self.assertRaisesRegex(ValueError, "unexpected products"):
            self.step("observe", **self.reads(reading, data=cart_data({TOMATO: 2})))
        checked = self.step("observe", **self.reads(reading, data=partial))
        self.assertEqual(checked["status"], "added")
        self.assertFalse(checked["cart_review"]["matches_review"])
        inverse = self.step("observe", **self.reads(self.step("remove"), data=partial))
        self.assertEqual(inverse["hosted_request"]["arguments"], {"operations": [{"productId": TOMATO, "quantity": -1}]})
        empty = cart_data()
        read = self.ack(inverse, empty)
        empty["totalGrossAmount"] = "50.00"
        empty["totalBreakdown"].update(surcharge="50.00", total="50.00")
        restored = self.step("observe", **self.reads(read, data=empty))
        self.assertEqual(restored["status"], "restored")
        self.assertFalse(restored["restoration_amounts_match"])
        self.assertEqual(restored["restored_amounts_ore"]["surcharge"], 5000)

    def test_oversized_prewrite_journal_preserves_original_readable_state(self):
        self.step("observe_menu_search", **self.reads(self.begin()))
        original = self.step("status")
        real_quote = menu.quote

        def oversized(context, views, choices):
            return {**real_quote(context, views, choices), "oversized": "x" * cart.JOURNAL_LIMIT}

        with patch.object(menu, "quote", side_effect=oversized), self.assertRaisesRegex(ValueError, "journal limit"):
            self.step("select_menu", choices=self.choices)
        self.assertEqual(self.step("status"), original)
        self.assertEqual(self.step("abort")["status"], "aborted")

    def priced_cart(self):
        filled = cart_data({TOMATO: 2, PASTA: 1}, tomato_price=TOMATO_PRICE + 100)
        lines = filled["groups"][0]["items"]
        lines[0]["totalGrossAmount"] = amount(2 * (TOMATO_PRICE + 100) - 50)
        net = 2 * (TOMATO_PRICE + 100) + PASTA_PRICE - 50 - 25 + 200
        filled["totalGrossAmount"] = amount(net)
        filled["totalBreakdown"].update(productDiscounts="-0.50", couponDiscount="-0.25",
                                        surcharge="2.00", total=amount(net))
        return filled

    def added_at_changed_prices(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        filled = self.priced_cart()
        added = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual(added["status"], "added")
        self.assertEqual(added["cart_price_review_start"], "review_cart_prices")
        return filled

    def test_price_review_uses_exact_accepted_cart_without_another_mutation(self):
        filled = self.added_at_changed_prices()
        original_id = self.identifier
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "still owns"):
            self.begin()
        self.identifier = original_id
        read = self.step("review_cart_prices")
        facts = self.reads(read, data=filled)
        with self.assertRaisesRegex(ValueError, "context changed"):
            self.step("observe_cart_prices", **{**facts, "addresses": [{"id": 100, "isSelected": True}]})
        with self.assertRaises(ValueError):
            self.step("observe_cart_prices", **{key: item for key, item in facts.items() if key != "cart"})
        for bad in (cart_data({TOMATO: 2}), cart_data({TOMATO: 1, PASTA: 1}),
                    cart_data({TOMATO: 2, PASTA: 1}, grouped=True), {**filled, "deliverySlot": {"id": 42}}):
            with self.assertRaisesRegex(ValueError, "products and quantities"):
                self.step("observe_cart_prices", **self.reads(read, data=bad))
        for field, bad_value in (("name", "Unreviewed"), ("description", "Premium, 400 g"), ("price", "unknown")):
            bad = deepcopy(filled)
            bad["groups"][0]["items"][0]["product"][field] = bad_value
            with self.assertRaisesRegex(ValueError, "identities, packages or itemized prices"):
                self.step("observe_cart_prices", **self.reads(read, data=bad))
        bad = deepcopy(filled)
        bad["groups"][0]["items"][0]["totalGrossAmount"] = "20.00"
        with self.assertRaisesRegex(ValueError, "itemized prices"):
            self.step("observe_cart_prices", **self.reads(read, data=bad))
        review = self.step("observe_cart_prices", **facts)["cart_price_review"]
        self.assertEqual(review["line_amount_basis"], "subtotal_after_product_discounts")
        tomato = next(row for row in review["products"] if row["product_id"] == TOMATO)
        self.assertEqual(tomato["package_description"], next(line["product"]["description"] for line in filled["groups"][0]["items"]
                                                             if line["product"]["id"] == TOMATO))
        self.assertEqual(tomato["reviewed_line_amount_ore"], 2 * TOMATO_PRICE)
        self.assertEqual(tomato["package_price_ore"], tomato["reviewed_package_price_ore"] + 100)
        total = review["cart_payable_ore"]
        self.assertEqual(total, 2 * (TOMATO_PRICE + 100) + PASTA_PRICE - 75 + 200)
        self.assertEqual(self.step("status")["cart_price_review"], review)
        for digest, price in (("0" * 64, total), (review["review_digest"], total + 1), (review["review_digest"], True)):
            with self.assertRaisesRegex(ValueError, "exact cart payable"):
                self.step("approve_cart_prices", review_digest=digest, approved_cart_total_ore=price)
        def approve(review):
            return self.step("approve_cart_prices", review_digest=review["review_digest"],
                             approved_cart_total_ore=review["cart_payable_ore"])
        observed = hosted_oda.response_time(review["observed_at"])
        self.assertEqual(hosted_oda.response_time(review["expires_at"]), observed + cart.timedelta(minutes=10))
        with patch.object(cart, "now", return_value=observed + cart.timedelta(minutes=6)):
            approved = approve(review)
            self.assertEqual([t["tool"] for t in approved["hosted_request"]["tools"]], list(cart.READ_TOOLS))
            with self.assertRaisesRegex(ValueError, "changed after price approval"):
                self.step("observe_cart_prices", **self.reads(approved, data=cart_data({TOMATO: 2, PASTA: 1})))
        newer_read = self.step("review_cart_prices")
        with self.assertRaisesRegex(ValueError, "different hosted Oda frame"):
            self.step("observe_cart_prices", **self.reads(approved, data=filled))
        newer = self.step("observe_cart_prices", **self.reads(newer_read, data=filled))["cart_price_review"]
        with self.assertRaisesRegex(ValueError, "exact cart payable"):
            approve(review)
        with patch.object(cart, "now", return_value=hosted_oda.response_time(newer["expires_at"])), \
                self.assertRaisesRegex(ValueError, "expired; run review_cart_prices again"):
            approve(newer)
        settled = self.step("observe_cart_prices", **self.reads(approve(newer), data=filled))
        self.assertEqual((settled["status"], settled["dispatch"], settled["cart_price_review"]["approved"]),
                         ("applied", False, True))
        self.assertEqual(cart.read_private(self.registry / "ledger.json")["write_generation"], 1)
        self.assertEqual(self.step("status")["cart_review"]["breakdown_ore"]["total"], total)
        self.identifier = str(uuid.uuid4())
        delivery_read = self.step("begin_delivery", slot_ref="oda:2027-01-04:4", authorized_addresses=self.addresses)
        self.assertEqual(delivery_read["status"], "delivery_read")
        self.step("abort")
        self.identifier = str(uuid.uuid4())
        undo = self.step("restore_menu", applied_operation_id=original_id)
        with self.assertRaisesRegex(ValueError, "since the applied menu receipt"):
            self.step("observe", **self.reads(undo, data=cart_data({TOMATO: 2, PASTA: 1})))
        self.assertEqual(self.step("observe", **self.reads(undo, data=filled))["hosted_request"]["arguments"]["operations"],
                         [{"productId": op["productId"], "quantity": -op["quantity"]} for op in
                          cart.mutation_arguments(cart.read_private(self.registry / (original_id + ".json")), 1)["operations"]])

    def test_existing_cart_price_acceptance_preserves_packages_and_original_inverse(self):
        baseline = cart_data({OATS: 1, TOMATO: 1})
        baseline["groups"][0]["items"][0]["product"]["description"] = "Oatmeal, 1 kg"
        filled = cart_data({OATS: 1, TOMATO: 2, PASTA: 1}, oats_price=OATS_PRICE + 50)
        filled["groups"][0]["items"][0]["product"]["description"] = "Oatmeal, 1 kg"
        write = self.step("observe", **self.reads(self.pre_add_existing(baseline), data=baseline))
        self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        read = self.step("review_cart_prices")
        substituted = deepcopy(filled)
        substituted["groups"][0]["items"][0]["product"]["description"] = "Sweet oats, 1 kg"
        with self.assertRaisesRegex(ValueError, "identities, packages"):
            self.step("observe_cart_prices", **self.reads(read, data=substituted))
        review = self.step("observe_cart_prices", **self.reads(read, data=filled))["cart_price_review"]
        check = self.step("approve_cart_prices", review_digest=review["review_digest"],
                          approved_cart_total_ore=review["cart_payable_ore"])
        self.assertEqual(self.step("observe_cart_prices", **self.reads(check, data=filled))["status"], "applied")
        original, self.identifier = self.identifier, str(uuid.uuid4())
        undo = self.step("restore_menu", applied_operation_id=original)
        inverse = self.step("observe", **self.reads(undo, data=filled))["hosted_request"]["arguments"]["operations"]
        self.assertCountEqual(inverse, [{"productId": TOMATO, "quantity": -1}, {"productId": PASTA, "quantity": -1}])

    def test_matching_itemized_discounts_need_no_revised_merchandise_approval(self):
        for lines_are_promotional in (False, True):
            with self.subTest(lines_are_promotional=lines_are_promotional):
                write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
                filled = cart_data({TOMATO: 2, PASTA: 1})
                subtotal = 2 * TOMATO_PRICE + PASTA_PRICE
                if lines_are_promotional:
                    subtotal += 50
                else:
                    filled["groups"][0]["items"][0]["totalGrossAmount"] = amount(2 * TOMATO_PRICE - 50)
                filled["totalGrossAmount"] = amount(subtotal - 50)
                filled["totalBreakdown"].update(subtotal=amount(subtotal), productDiscounts="-0.50",
                                                total=filled["totalGrossAmount"])
                checked = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
                self.assertEqual((checked["status"], checked["dispatch"]), ("applied", False))
                self.assertTrue(checked["cart_review"]["matches_itemized_discount"])
                self.identifier = str(uuid.uuid4())

    def test_reprice_cannot_settle_a_partial_restore_or_an_unverified_original_product(self):
        filled = self.priced_cart()
        for mode, partial, changed_product in (("keep", True, False), ("restore", False, False), ("keep", False, True)):
            with self.subTest(mode=mode, partial=partial, changed_product=changed_product):
                write = self.step("observe", **self.reads(self.pre_add(mode=mode)))
                original = cart_data({TOMATO: 2}) if partial else deepcopy(filled)
                if changed_product:
                    original["groups"][0]["items"][0]["product"]["description"] = "2 kg"
                receipt = self.ack(write, original)
                actual = original if partial else filled
                self.step("observe", **self.reads(receipt, data=actual))
                if changed_product:
                    status = self.step("status")
                    self.assertNotIn("cart_price_review_start", status)
                    self.assertIn("owner's request", status["cart_recovery_guidance"])
                    with self.assertRaisesRegex(ValueError, "verified, complete"):
                        self.step("review_cart_prices")
                else:
                    with self.assertRaisesRegex(ValueError, "complete saved-menu keep addition"):
                        self.step("review_cart_prices")
                self.step("observe_recovery", **self.reads(self.step("recheck")))
                self.identifier = str(uuid.uuid4())

    def test_old_price_receipt_remains_readable_and_eligible_for_cleanup(self):
        filled = self.added_at_changed_prices()
        path = self.registry / "ledger.json"
        ledger = cart.read_private(path)
        menu = ledger["current"]["menu"]
        menu.pop("package_descriptions")
        for key in ("cart_review", "add_reply_prices"):
            # The first saved-menu journal had no separate quantity proof.
            menu[key] = {name: value for name, value in menu[key].items()
                         if name in ("currency", "line_amounts_ore", "breakdown_ore", "product_details_match",
                                     "matches_review")}
        install.write_json(path, ledger)
        self.assertNotIn("cart_price_review_start", self.step("status"))
        with self.assertRaisesRegex(ValueError, "complete saved-menu keep addition"):
            self.step("review_cart_prices")
        inverse = self.step("observe", **self.reads(self.step("remove"), data=filled))
        restored = self.step("observe", **self.reads(self.ack(inverse, cart_data())))
        self.assertEqual(restored["status"], "restored")

    def test_same_size_replacement_label_at_quoted_price_requires_reconciliation(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        filled = cart_data({TOMATO: 2, PASTA: 1})
        altered = deepcopy(filled)
        altered["groups"][0]["items"][0]["product"]["description"] = "Chilli-flavoured, 400 g"
        result = self.step("observe", **self.reads(self.ack(write, filled), data=altered))
        self.assertEqual(result["status"], "added")
        self.assertFalse(result["cart_review"]["product_identity_match"])
        self.assertFalse(result["cart_review"]["matches_review"])

    def legacy_price_read(self, *, original_marker=None):
        filled = self.added_at_changed_prices()
        path = self.registry / "ledger.json"
        ledger = cart.read_private(path)
        legacy = ledger["current"]["menu"]
        legacy.pop("package_descriptions")
        old_fields = {"currency", "line_amounts_ore", "breakdown_ore", "product_details_match",
                      "quantities_match", "matches_review"}
        for field in ("add_reply_prices", "cart_review"):
            legacy[field] = {k: v for k, v in legacy[field].items() if k in old_fields}
        if original_marker is not None:
            filled["groups"][0]["items"][0]["product"]["previously_bought"] = original_marker
            ledger["current"]["add_response"]["response_sha256"] = hosted_oda.arguments_digest(filled)
        install.write_json(path, ledger)
        self.step("defer")
        self.build["installed_runtime_sha256"] = "e" * 64
        return self.step("review_cart_prices"), filled

    def test_legacy_raw_cart_digest_still_requires_the_exact_previous_evidence(self):
        read, filled = self.legacy_price_read(original_marker=True)
        product = filled["groups"][0]["items"][0]["product"]
        product["previously_bought"] = False
        with self.assertRaisesRegex(ValueError, "insufficient matching product evidence"):
            self.step("observe_cart_prices", **self.reads(read, data=filled))
        product["previously_bought"] = True
        self.assertIn("cart_price_review", self.step("observe_cart_prices", **self.reads(read, data=filled)))

    def test_legacy_added_record_reprices_only_with_original_product_evidence(self):
        read, filled = self.legacy_price_read()
        with self.assertRaisesRegex(ValueError, "insufficient matching product evidence"):
            self.step("observe_cart_prices", **self.reads(read, data=cart_data({TOMATO: 2, PASTA: 1})))
        # The original pre-marker receipt still binds the entire basket. A fresh
        # account flag cannot invalidate that proof or prove a different basket.
        item = filled["groups"][0]["items"][0]["product"]
        item["previously_bought"] = True
        review = self.step("observe_cart_prices", **self.reads(read, data=filled))["cart_price_review"]
        item["previously_bought"] = False
        final = self.step("approve_cart_prices", review_digest=review["review_digest"],
                          approved_cart_total_ore=review["cart_payable_ore"])
        self.assertEqual(self.step("observe_cart_prices", **self.reads(final, data=filled))["status"], "applied")

    def test_keep_mode_checks_original_and_fresh_prices_and_preserves_cleanup(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        changed = cart_data({TOMATO: 2, PASTA: 1}, tomato_price=TOMATO_PRICE + 10)
        read = self.ack(write, changed)
        observed = self.step("observe", **self.reads(read, data=cart_data({TOMATO: 2, PASTA: 1})))
        self.assertEqual(observed["status"], "added")
        self.assertFalse(observed["add_reply_prices"]["matches_review"])
        self.assertEqual(self.step("remove")["status"], "checking_remove")

    def test_keep_mode_requires_package_in_the_independent_cart_read(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        filled = cart_data({TOMATO: 2, PASTA: 1})
        read = self.ack(write, filled)
        filled["groups"][0]["items"][0]["product"]["description"] = "200 g"
        added = self.step("observe", **self.reads(read, data=filled))
        self.assertEqual(added["status"], "added")
        self.assertFalse(added["cart_review"]["product_details_match"])
        self.assertEqual(self.step("remove")["status"], "checking_remove")

    def test_keep_mode_finishes_with_no_second_dispatch(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        filled = cart_data({TOMATO: 2, PASTA: 1})
        result = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual(result["status"], "applied")
        self.assertNotIn("hosted_request", result)
        self.assertFalse(result["dispatch"])
        self.assertEqual(self.step("status"), result)

    def test_keep_mode_does_not_finish_if_an_incomplete_cart_reports_the_full_price(self):
        write = self.step("observe", **self.reads(self.pre_add(mode="keep")))
        partial = cart_data({TOMATO: 1, PASTA: 1})
        partial["groups"][0]["items"][0]["totalGrossAmount"] = amount(2 * TOMATO_PRICE)
        partial["totalGrossAmount"] = amount(2 * TOMATO_PRICE + PASTA_PRICE)
        partial["totalBreakdown"].update(subtotal=partial["totalGrossAmount"], total=partial["totalGrossAmount"])
        result = self.step("observe", **self.reads(self.ack(write, partial), data=partial))
        self.assertEqual(result["status"], "added")
        self.assertFalse(result["cart_review"]["quantities_match"])
        self.assertFalse(result["cart_review"]["matches_review"])

    def test_keep_preserves_existing_cart_and_restores_only_its_additions(self):
        applied_id = self.identifier
        write, baseline, filled = self.apply_existing()
        self.assertEqual({row["productId"]: row["quantity"] for row in write["hosted_request"]["arguments"]["operations"]},
                         {TOMATO: 1, PASTA: 1})
        applied = self.step("status")
        self.assertEqual(applied["quote"]["additional_merchandise_ore"], 3440)
        self.assertEqual(applied["quote"]["resulting_merchandise_ore"], 9710)
        self.assertEqual(applied["cart_review"]["line_amounts_ore"][str(OATS)], 4980)
        self.assertEqual(applied["cart_evidence_scope"], "historical_application")
        path = self.registry / (applied_id + ".json")
        original = path.read_bytes()
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "latest verified"):
            cart.run(self.state, self.registry, self.identifier, {"action": "restore_menu", "applied_operation_id": applied_id},
                     "different_plugin_fixture", self.build)
        checking = self.step("restore_menu", applied_operation_id=applied_id)
        self.assertFalse(checking["dispatch"])
        self.assertFalse(checking["add_acknowledged"])
        self.assertEqual(checking["restores_operation_id"], applied_id)
        self.assertNotIn("cart_review", checking)
        self.assertNotIn("hosted_request", self.step("restore_menu", applied_operation_id=applied_id))
        with self.assertRaisesRegex(ValueError, "account/address context changed"):
            self.step("observe", **{**self.reads(checking, data=filled), "addresses": [{"id": 97, "isSelected": True}]})
        with self.assertRaisesRegex(ValueError, "cart changed"):
            changed = cart_data({TOMATO: 2, OATS: 2, PASTA: 1}, oats_price=OATS_PRICE + 1)
            self.step("observe", **self.reads(checking, data=changed))
        undo = self.step("observe", **self.reads(checking, data=filled))
        self.assertTrue(undo["dispatch"])
        self.assertEqual({row["productId"]: row["quantity"] for row in undo["hosted_request"]["arguments"]["operations"]},
                         {TOMATO: -1, PASTA: -1})
        received = self.ack(undo, baseline)
        self.assertEqual(received["status"], "verify_remove")
        self.assertTrue(received["remove_reply_lines_match"])
        self.assertTrue(received["independent_cart_read_required"])
        self.assertNotIn("restored_lines_match", received)
        self.assertNotIn("restoration_amounts_match", received)
        result = self.step("observe", **self.reads(received, data=baseline))
        self.assertEqual(result["status"], "restored")
        self.assertTrue(result["restoration_amounts_match"])
        self.assertTrue(result["restored_lines_match"])
        self.assertNotIn("independent_cart_read_required", result)
        self.assertEqual(path.read_bytes(), original)
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "latest verified"):
            self.step("restore_menu", applied_operation_id=applied_id)

    def test_damaged_applied_menu_receipt_cannot_start_an_undo(self):
        applied_id = self.identifier
        baseline = cart_data()
        write = self.step("observe", **self.reads(self.pre_add_existing(baseline), data=baseline))
        filled = cart_data({TOMATO: 2, PASTA: 1})
        self.assertEqual(self.step("observe", **self.reads(self.ack(write, filled), data=filled))["status"], "applied")
        path = self.registry / (applied_id + ".json")
        original = install.bounded_json(path)
        saved_menu = original["menu"]
        bad_source = dict(saved_menu["source"])
        del bad_source["menu_ref"]
        ledger = self.registry / "ledger.json"
        before = ledger.read_bytes()
        self.identifier = str(uuid.uuid4())
        for field, damaged in (("quote", None), ("quote", {"items": [None]}), ("source", bad_source),
                               ("baseline_amounts_ore", None), ("baseline_cart", {}), ("baseline_cart", None),
                               ("baseline_cart", {**saved_menu["baseline_cart"], "lines": {str(OATS): {"quantity": "1"}}})):
            with self.subTest(field=field, damaged=damaged):
                edited_menu = dict(saved_menu)
                if damaged is None:
                    del edited_menu[field]
                else:
                    edited_menu[field] = damaged
                install.write_json(path, {**original, "menu": edited_menu})
                with self.assertRaisesRegex(ValueError, "menu receipt is invalid"):
                    self.step("restore_menu", applied_operation_id=applied_id)
                self.assertEqual(ledger.read_bytes(), before)

    def test_existing_cart_must_match_at_both_preflight_checks(self):
        original = cart_data({TOMATO: 1, OATS: 2})
        review = self.review_existing(original)
        verifying = self.step("approve_menu", review_digest=review["review_digest"])
        changed_quantities = cart_data({TOMATO: 1, OATS: 1})
        with self.assertRaisesRegex(ValueError, "unexpected products"):
            self.step("observe", **self.reads(verifying, data=changed_quantities))
        self.step("observe", **self.reads(verifying, data=original))
        checking = self.step("add")
        with self.assertRaisesRegex(ValueError, "existing Oda cart changed after review"):
            self.step("observe", **self.reads(checking, data=cart_data({TOMATO: 1, OATS: 2}, oats_price=OATS_PRICE + 1)))
        self.assertEqual(self.step("status")["status"], "checking_add")

    def test_existing_unparsed_description_drift_is_detected(self):
        original = cart_data({OATS: 1})
        product = original["groups"][0]["items"][0]["product"]
        product["description"] = "Pakningsinfo ikke oppgitt"
        checking = self.pre_add_existing(original)
        product["description"] = "Pakning som beskrevet av produsenten"
        with self.assertRaisesRegex(ValueError, "existing Oda cart changed after review"):
            self.step("observe", **self.reads(checking, data=original))

    def test_keep_checks_original_details_of_existing_products_that_overlap_the_menu(self):
        baseline = cart_data({TOMATO: 1, OATS: 2})
        checking = self.pre_add_existing(baseline)
        write = self.step("observe", **self.reads(checking, data=baseline))
        filled = cart_data({TOMATO: 2, OATS: 2, PASTA: 1})
        tomato = next(line["product"] for line in filled["groups"][0]["items"] if line["product"]["id"] == TOMATO)
        tomato["description"] = "Økologisk, 400 g"
        result = self.step("observe", **self.reads(self.ack(write, filled), data=filled))
        self.assertEqual(result["status"], "added")
        self.assertFalse(result["cart_review"]["product_details_match"])
        self.assertFalse(result["cart_review"]["matches_review"])

    def test_fully_covered_menu_does_not_add_or_create_a_restore_entitlement(self):
        initial = self.identifier
        filled = cart_data({TOMATO: 3, OATS: 2, PASTA: 1})
        checking = self.pre_add_existing(filled)
        after = self.step("observe", **self.reads(checking, data=filled))
        self.assertEqual(after["status"], "unchanged")
        self.assertEqual(after["cart_evidence_scope"], "historical_cart_read")
        self.assertFalse(after["dispatch"])
        self.assertNotIn("hosted_request", after)
        self.assertEqual(after["quote"]["additional_package_count"], 0)
        self.assertTrue(after["cart_review"]["matches_review"])
        self.assertEqual(install.bounded_json(self.registry / "ledger.json")["write_generation"], 0)
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "latest verified"):
            self.step("restore_menu", applied_operation_id=initial)

    def test_partial_cleanup_preserves_all_existing_quantities(self):
        baseline = cart_data({TOMATO: 1, OATS: 2})
        checking = self.pre_add_existing(baseline)
        write = self.step("observe", **self.reads(checking, data=baseline))
        underfilled = cart_data({TOMATO: 2, OATS: 2})
        receipt = self.ack(write, underfilled)
        self.assertEqual(receipt["partial_add_quantities"], {str(TOMATO): 1})
        self.assertEqual(self.step("observe", **self.reads(receipt, data=underfilled))["status"], "added")
        undo = self.step("observe", **self.reads(self.step("remove"), data=underfilled))
        self.assertEqual(undo["hosted_request"]["arguments"]["operations"], [{"productId": TOMATO, "quantity": -1}])

    def test_partial_reply_cannot_launder_a_removed_existing_item(self):
        baseline = cart_data({TOMATO: 1, OATS: 2})
        write = self.step("observe", **self.reads(self.pre_add_existing(baseline), data=baseline))
        wrong = self.ack(write, cart_data({TOMATO: 2, OATS: 1, PASTA: 1}))
        self.assertEqual(wrong["status"], "add_response_unverified")
        with self.assertRaisesRegex(ValueError, "does not allow"):
            self.step("remove")

    def test_deferred_nonempty_menu_requires_baseline_compatible_maintenance_target(self):
        baseline = cart_data({OATS: 2})
        write = self.step("observe", **self.reads(self.pre_add_existing(baseline), data=baseline))
        self.ack(write, cart_data({TOMATO: 2, OATS: 2, PASTA: 1}))
        self.step("defer")
        target = self.root / "program-rollback"
        target.mkdir()
        (target / "hosted_oda_menu.py").touch()
        with self.assertRaisesRegex(ValueError, "cannot preserve"):
            cart.require_idle(self.state, target_program=target)
        (target / "hosted_oda_cart.py").write_text("BASELINE_JOURNAL_VERSION = 1\n")
        cart.require_idle(self.state, target_program=target)

    def test_deferred_empty_keep_preserves_the_undo_receipt_on_maintenance(self):
        write = self.step("observe", **self.reads(self.pre_add("keep")))
        self.ack(write, cart_data({TOMATO: 2, PASTA: 1}))
        self.step("defer")
        target = self.root / "program-rollback"
        target.mkdir()
        (target / "hosted_oda_menu.py").touch()
        module = target / "hosted_oda_cart.py"
        module.write_text("BASELINE_JOURNAL_VERSION = 1\n")
        with self.assertRaisesRegex(ValueError, "undo receipt"):
            cart.require_idle(self.state, target_program=target)
        module.write_text("BASELINE_JOURNAL_VERSION = 1\nEMPTY_KEEP_JOURNAL_VERSION = 1\n")
        cart.require_idle(self.state, target_program=target)

    def test_deferred_selected_empty_keep_requires_both_selected_and_empty_keep_support(self):
        selected = next(ref for ref, product in self.choices.items() if product == TOMATO)
        first = self.begin("keep", selected_requirement_ids=[selected])
        self.step("observe_menu_search", **self.reads(first))
        review = self.step("select_menu", choices={selected: TOMATO})
        fresh = self.step("approve_menu", review_digest=review["review_digest"])
        self.step("observe", **self.reads(fresh))
        write = self.step("observe", **self.reads(self.step("add")))
        self.ack(write, cart_data({TOMATO: 2}))
        self.step("defer")
        target = self.root / "rollback"
        target.mkdir()
        (target / "hosted_oda_menu.py").touch()
        declarations = ("BASELINE_JOURNAL_VERSION = 1", "SELECTED_MENU_JOURNAL_VERSION = 1", "EMPTY_KEEP_JOURNAL_VERSION = 1")
        for omitted, error in ((1, "selected Oda"), (2, "undo receipt"), (None, None)):
            (target / "hosted_oda_cart.py").write_text("\n".join(line for i, line in enumerate(declarations) if i != omitted))
            if error:
                with self.assertRaisesRegex(ValueError, error):
                    cart.require_idle(self.state, target_program=target)
            else:
                cart.require_idle(self.state, target_program=target)

    def test_deferred_linked_undo_requires_its_own_acknowledged_inverse(self):
        original = self.identifier
        _, baseline, _ = self.apply_existing()
        self.identifier = str(uuid.uuid4())
        self.step("restore_menu", applied_operation_id=original)
        self.step("defer")
        ledger = self.registry / "ledger.json"
        generation = install.bounded_json(ledger)["write_generation"]
        self.build = {**self.build, "source_commit": "e" * 40}
        recovered = self.step("observe_recovery", **self.reads(self.step("recheck"), data=baseline))
        self.assertEqual(recovered["status"], "added")
        self.assertEqual(recovered["recovery_observation"]["cart"], "baseline_unreserved")
        self.assertFalse(recovered["remove_acknowledged"])
        aborted = self.step("abort")
        self.assertEqual(aborted["status"], "aborted")
        self.assertFalse(aborted["dispatch"])
        self.assertNotIn("hosted_request", aborted)
        self.assertEqual(install.bounded_json(ledger)["write_generation"], generation)

    def test_linked_undo_lost_reply_stays_pending_after_restart_and_baseline_read(self):
        original = self.identifier
        _, baseline, filled = self.apply_existing()
        self.identifier = str(uuid.uuid4())
        checking = self.step("restore_menu", applied_operation_id=original)
        inverse = self.step("observe", **self.reads(checking, data=filled))
        self.assertTrue(inverse["dispatch"])
        self.assertNotIn("hosted_request", self.step("restore_menu", applied_operation_id=original))
        evidence = self.step("observe_recovery", **self.reads(self.step("recheck"), data=baseline))
        self.assertEqual(evidence["status"], "awaiting_remove_response")
        self.assertFalse(evidence["remove_acknowledged"])
        with self.assertRaisesRegex(ValueError, "does not allow"):
            self.step("remove")
        with patch.object(cart, "now", return_value=hosted_oda.response_time(inverse["hosted_request"]["expires_at"])):
            self.step("defer")
        self.build = {**self.build, "source_commit": "e" * 40}
        with self.assertRaisesRegex(ValueError, "original active hosted Oda operation"):
            self.step("abort")
        self.assertEqual(self.step("status")["status"], "awaiting_remove_response")

    def test_newer_dispatched_operation_prevents_undo_of_old_keep_even_with_matched_cart(self):
        older = self.identifier
        _, _, filled = self.apply_existing()
        self.identifier = str(uuid.uuid4())
        checking = self.pre_add_existing(cart_data({OATS: 2}))
        write = self.step("observe", **self.reads(checking, data=cart_data({OATS: 2})))
        self.assertEqual(self.step("observe", **self.reads(self.ack(write, filled), data=filled))["status"], "applied")
        self.identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "latest verified"):
            self.step("restore_menu", applied_operation_id=older)

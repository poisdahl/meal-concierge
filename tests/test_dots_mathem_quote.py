"""Selected Mathem catalog quotes use saved amounts and cannot change the cart."""
import time
import unittest
from unittest.mock import patch
import uuid

import dots_mathem
import test_dots_mathem as transport
from test_meal_concierge_planner import recipe


class MathemQuoteTests(unittest.TestCase):
    def setUp(self):
        self.dot = transport.MathemTransportTests()
        self.addCleanup(self.dot.doCleanups)
        self.dot.setUp()
        self.assertTrue(self.dot.connect()["ok"])
        dish = recipe("Äggrätt", "sv", ingredient="ägg", unit="stk")
        dish["ingredients"][0].update(raw="8 st ägg", quantity=8)
        dish["ingredients"].append({"raw": "5 g ris", "quantity": 5, "unit": "g", "item": "ris", "scalable": True})
        saved = self.result({"operation": "recipes", "action": "save", "recipe": dish, "idempotency_key": "sv-quote"})["recipe"]
        self.result({"operation": "menu", "action": "save", "menu": {"week": "2026-W50",
            "dishes": [{"recipe_ref": {"id": saved["id"], "revision": saved["revision"]}, "portions": 2}],
            "schedule": [{"day": "2026-12-07", "meal": saved["name"], "portions": 2}]}})
        listed = self.result({"operation": "shopping_list", "action": "get"})
        self.ids = {row["item"]: row["id"] for row in listed["items"]}
        self.request = {"operation": "shopping_list", "action": "quote", "menu_ref": listed["menu_ref"],
                        "list_ref": listed["list_ref"], "selected_requirement_ids": [self.ids["ägg"]]}
        self.state = self.dot.home / "native-mathem" / "state" / "state.json"
        self.dot.host.frames.clear()

    def result(self, request, identifier=None):
        reply = self.dot.call(request, identifier)
        self.assertTrue(reply["ok"], reply)
        return reply["result"]

    def test_exact_saved_amount_uses_covering_swedish_packs_and_reads_only_selected_product(self):
        before = self.state.read_bytes()
        identifier = str(uuid.uuid4())
        quote = self.result({**self.request, "response_view": "agent"}, identifier)
        self.assertTrue(self.dot.call({**self.request, "response_view": "agent"}, identifier)["historical"])
        self.assertEqual((quote["status"], quote["currency"], quote["merchandise_ore"]), ("quoted", "SEK", 6000))
        self.assertEqual(quote["selected_requirement_ids"], [self.ids["ägg"]])
        item, = quote["items"]
        self.assertEqual((item["required"], item["unit"]), ({"numerator": 8, "denominator": 1}, "count"))
        self.assertEqual((item["price_status"], item["package_count"], item["package_price_ore"]), ("exact", 2, 3000))
        self.assertEqual(item["package"]["unit"], "count")
        self.assertFalse(quote["cart_changed"])
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual([(f["tool"], f["effect"]) for f in self.dot.host.frames],
                         [("get_delivery_addresses", "read"), ("product_search", "read")])
        self.assertEqual(self.dot.host.frames[-1]["arguments"]["queries"], ["ägg"])
        self.assertIn("shopping_list quote", dots_mathem.discovery(self.dot.home)["shopping_list_quote"])

    def test_recorded_stock_changes_the_required_amount_and_package_price(self):
        listed = self.result({"operation": "shopping_list", "action": "get"})
        stock = listed["stock_check"]
        egg = next(row for row in stock["items"] if row["item"] == "ägg")
        adjusted = self.result({"operation": "shopping_list", "action": "record_stock", "stock_ref": stock["stock_ref"],
                                "stock_answers": [{"requirement_id": egg["requirement_id"], "action": "have_quantity",
                                                   "quantity": 3, "unit": "count"}]})
        self.assertEqual(adjusted["menu_ref"], self.request["menu_ref"])
        self.assertNotEqual(adjusted["list_ref"], self.request["list_ref"])
        self.assertFalse(self.dot.call(self.request)["ok"])
        current = next(row for row in adjusted["items"] if row["item"] == "ägg")
        self.assertEqual(current["confirmed_pantry_quantity"], {"numerator": 3, "denominator": 1})
        before = self.state.read_bytes()
        quoted = self.result({**self.request, "list_ref": adjusted["list_ref"], "selected_requirement_ids": [current["id"]]})
        row, = quoted["items"]
        self.assertEqual(row["required"], {"numerator": 5, "denominator": 1})
        self.assertEqual((row["package_count"], quoted["merchandise_ore"]), (1, 3000))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(all(frame["effect"] == "read" for frame in self.dot.host.frames))

    def test_expired_or_missing_search_returns_unresolved_without_prices(self):
        with patch("planning_operations.time", wraps=time) as clock:
            clock.monotonic.return_value = float("inf")
            expired = self.result(self.request)
        with patch.object(dots_mathem.MathemApplication, "_product_observations", return_value={}):
            missing = self.result(self.request)
        for quote, reason in ((expired, "provider_search_deadline"), (missing, "provider_search_unavailable")):
            row, = quote["items"]
            self.assertEqual((row["status"], row["reasons"], row["candidates"]), ("unresolved", [reason], []))
            self.assertIsNone(quote["merchandise_ore"])
        self.assertFalse(any(frame["tool"] == "product_search" for frame in self.dot.host.frames))

    def test_ambiguous_ingredient_needs_current_candidate_and_unavailable_price_stays_unresolved(self):
        def result_rows(frame, reply):
            if frame.get("tool") != "product_search":
                return
            product, = reply["structuredContent"]["result"][0]["products"]
            if frame["arguments"]["queries"] == ["ägg"]:
                product["name"] = "Ekologiska ägg"
            else:
                product.update(id=23, name="Ris", description="1 kg", price="okänt pris")

        self.dot.host.reply_filter = result_rows
        request = {**self.request, "selected_requirement_ids": list(self.ids.values())}
        unpriced = self.result(request)
        self.assertEqual(unpriced["status"], "needs_review")
        self.assertIsNone(unpriced["merchandise_ore"])
        self.assertEqual(unpriced["priced_merchandise_subtotal_ore"], 0)
        egg = next(x for x in unpriced["items"] if x["ingredient"] == "ägg")
        self.assertEqual(egg["candidates"][0]["name"], "Ekologiska ägg")
        self.assertEqual(egg["reasons"], ["exact_candidate_scope_needs_selection"])
        partial = self.result({**request, "candidate_approvals": [{"requirement_id": self.ids["ägg"], "candidate_refs": [12]}]})
        self.assertIsNone(partial["merchandise_ore"])
        self.assertEqual(partial["priced_merchandise_subtotal_ore"], 6000)
        rice = next(x for x in partial["items"] if x["ingredient"] == "ris")
        self.assertEqual(rice["status"], "unresolved")
        self.assertIsNone(rice["merchandise_ore"])
        self.assertTrue(rice["reasons"])
        self.assertTrue(all(f["effect"] == "read" for f in self.dot.host.frames))

    def test_variable_weight_observation_is_explicitly_estimated_and_incompatible_units_remain_open(self):
        def weight(frame, reply):
            if frame.get("tool") == "product_search":
                row, = reply["structuredContent"]["result"][0]["products"]
                row.update(id=23, name="Ris", description="cirka 500 g", price="22,50 kr")

        self.dot.host.reply_filter = weight
        quote = self.result({**self.request, "selected_requirement_ids": [self.ids["ris"]]})
        row, = quote["items"]
        self.assertEqual((quote["estimated"], row["price_status"], row["coverage_status"]),
                         (True, "estimate", "variable_weight_expected"))
        self.assertEqual((row["package_count"], row["package_price_ore"], quote["merchandise_ore"]), (1, 2250, 2250))
        incompatible = self.result({**self.request, "candidate_approvals": [
            {"requirement_id": self.ids["ägg"], "candidate_refs": [23]}]})
        self.assertEqual(incompatible["status"], "needs_review")
        self.assertIsNone(incompatible["merchandise_ore"])
        self.assertTrue(all(f["effect"] == "read" for f in self.dot.host.frames))

    def test_two_exact_names_require_a_choice_and_only_its_own_dietary_evidence_and_price_apply(self):
        self.result({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": "milk"}]}}})
        def identical_names(frame, reply):
            if frame.get("tool") == "product_search":
                products = reply["structuredContent"]["result"][0]["products"]
                products.append({**products[0], "id": 24, "description": "12 st", "price": "45,00 kr"})

        def evidence(ref, *, deadline):
            return {"allergens": ["mjölk"]} if ref == "12" else {"allergen_free_from": ["milk"]}

        self.dot.host.reply_filter = identical_names
        original = self.state.read_bytes()
        with patch.object(dots_mathem.AttachedMathem, "product_dietary_evidence", side_effect=evidence) as details:
            undecided = self.result(self.request)
            details.assert_not_called()
            egg, = undecided["items"]
            self.assertEqual((undecided["status"], undecided["priced_merchandise_subtotal_ore"], undecided["merchandise_ore"]),
                             ("needs_review", 0, None))
            self.assertEqual(egg["status"], "unresolved")
            self.assertEqual([candidate["product_ref"] for candidate in egg["candidates"]], [12, 24])
            self.assertEqual({candidate["name"] for candidate in egg["candidates"]}, {"Ägg"})

            def choose(ref):
                return self.result({**self.request, "candidate_approvals": [
                    {"requirement_id": self.ids["ägg"], "candidate_refs": [ref]}]})

            rejected = choose(12)
            egg, = rejected["items"]
            self.assertEqual((egg["status"], rejected["priced_merchandise_subtotal_ore"], rejected["merchandise_ore"]),
                             ("unresolved", 0, None))
            self.assertEqual([candidate["product_ref"] for candidate in egg["candidates"]], [24])
            approved = choose(24)
            egg, = approved["items"]
            self.assertEqual([call.args for call in details.call_args_list], [("12",), ("24",)])
            self.assertEqual((egg["requirement_id"], egg["required"], egg["unit"]),
                             (self.ids["ägg"], {"numerator": 8, "denominator": 1}, "count"))
            self.assertEqual((egg["product_ref"], egg["package_count"], approved["merchandise_ore"]), (24, 1, 4500))
        self.assertEqual(self.state.read_bytes(), original)

    def test_selected_details_block_a_conflict_in_both_automatic_and_reviewed_quotes(self):
        self.result({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": "milk"}]}}})
        original = self.state.read_bytes()
        for extra in ({}, {"candidate_approvals": [{"requirement_id": self.ids["ägg"], "candidate_refs": [12]}]}):
            with self.subTest(extra=extra), patch.object(dots_mathem.AttachedMathem, "product_dietary_evidence",
                                                        return_value={"allergens": ["mjölk"]}) as details:
                quote = self.result({**self.request, **extra})
                self.assertEqual(details.call_count, 1)
                self.assertEqual(details.call_args.args, ("12",))
                self.assertIsNotNone(details.call_args.kwargs["deadline"])
                self.assertIsNone(quote["merchandise_ore"])
                self.assertEqual(quote["items"][0]["candidates"], [])
        with patch.object(dots_mathem.AttachedMathem, "product_dietary_evidence",
                          return_value={"unavailable": "detail_time_budget_exhausted"}):
            pending = self.result(self.request)
            self.assertIsNone(pending["merchandise_ore"])
            self.assertIn("product_detail_pending", pending["items"][0]["reasons"])
        self.assertEqual(self.state.read_bytes(), original)

    def test_candidate_review_skips_unavailable_blocked_and_swedish_pet_food(self):
        self.result({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": "milk"}]}}})
        pet = "Kattmat"
        def offers(frame, reply):
            if frame.get("tool") == "product_search":
                rowset = reply["structuredContent"]["result"][0]["products"]
                row = rowset[0]
                rowset[:] = [{**row, "name": pet},
                             {**row, "name": "Ägg", "availability": False, "id": 13},
                             {**row, "name": "Ägg", "allergens": ["milk"], "id": 14},
                             {**row, "name": "Ekologiska ägg", "id": 15}]

        self.dot.host.reply_filter = offers
        with patch.object(dots_mathem.AttachedMathem, "product_dietary_evidence", return_value={"allergens": []}) as details:
            for pet in ("Kattmat", "Hundmat", "Kattfoder", "Hundfoder"):
                for chosen in (None, 12, 13, 14):
                    extra = {} if chosen is None else {"candidate_approvals": [
                        {"requirement_id": self.ids["ägg"], "candidate_refs": [chosen]}]}
                    with self.subTest(product=pet, extra=extra):
                        quote = self.result({**self.request, **extra})
                        self.assertIsNone(quote["merchandise_ore"])
                        row, = quote["items"]
                        self.assertEqual([candidate["product_ref"] for candidate in row["candidates"]], [15])
                details.assert_not_called()

    def test_conflicting_catalog_evidence_for_one_sku_blocks_it_across_selected_rows(self):
        self.result({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": "milk"}]}}})
        def conflict(frame, reply):
            if frame.get("tool") == "product_search" and frame["arguments"]["queries"] == ["ris"]:
                row, = reply["structuredContent"]["result"][0]["products"]
                row.update(name="Ris", description="500 g", allergens=["milk"])  # SKU 12 from both searches.

        self.dot.host.reply_filter = conflict
        with patch.object(dots_mathem.AttachedMathem, "product_dietary_evidence") as details:
            for choices in ([], [{"requirement_id": self.ids["ägg"], "candidate_refs": [12]}]):
                with self.subTest(choices=choices):
                    quote = self.result({**self.request, "selected_requirement_ids": list(self.ids.values()),
                                         "candidate_approvals": choices})
                    self.assertIsNone(quote["merchandise_ore"])
                    self.assertEqual(quote["priced_merchandise_subtotal_ore"], 0)
                    self.assertTrue(all(row["status"] == "unresolved" and not row["candidates"] for row in quote["items"]))
            details.assert_not_called()

    def test_foreign_duplicate_unmeasured_and_stale_selections_never_search_or_mutate(self):
        original = self.state.read_bytes()
        for arguments in ({"selected_requirement_ids": []},
                          {"selected_requirement_ids": [self.ids["ägg"]] * 2},
                          {"selected_requirement_ids": ["extra:food"]}, {"selected_requirement_ids": [{}]},
                          {"menu_ref": {**self.request["menu_ref"], "revision": 99}},
                          {"menu_ref": {**self.request["menu_ref"], "revision": True}},
                          {"candidate_approvals": [{"requirement_id": self.ids["ris"], "candidate_refs": [12]}]},
                          {"quantity": 1}):
            with self.subTest(arguments=arguments):
                self.assertFalse(self.dot.call({**self.request, **arguments})["ok"])
        self.assertEqual(self.state.read_bytes(), original)
        self.result({"operation": "shopping_list", "action": "update", "list_ref": self.request["list_ref"],
                     "checked_items": {self.ids["ris"]: True}})
        self.assertFalse(self.dot.call(self.request)["ok"])
        self.assertFalse(any(f["tool"] == "product_search" for f in self.dot.host.frames))

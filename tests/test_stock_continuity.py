"""Menu edits debit quantified request stock once, before purchase planning."""
from datetime import date
from pathlib import Path
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError, StateStore
import menu_planning as mp
from recipe_quantities import read_quantity
from service import Application
import test_meal_concierge_pantry_selection as pantry
import test_shopping_lists as shopping


class StockContinuityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = pantry.PantrySelectionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app, self.store = self.fixture.app, self.fixture.store
        self.refs = [self.fixture.save("Rice meal " + str(i), "rice-" + str(i)) for i in range(3)]

    def save(self, quantity, days=1):
        return self.fixture.menu(self.fixture.plan(self.refs[:days], days=days, available_ingredients=[
            {"item": "ris", "quantity": quantity, "unit": "g"}]))

    def outcome(self, menu, action="mark_cooked", **fields):
        slot = menu["slots"][0]
        result = self.app.handle({"operation": "recipes", "action": action, "menu_id": menu["menu_id"],
                                  "expected_revision": menu["revision"], "slot_id": slot["slot_id"], **fields})
        self.assertEqual(result["cooked"], action == "mark_cooked")

    def add(self, menu, ref, day=8, *, edit=False):
        slot = {"date": f"2026-09-{day:02d}", "meal_type": "dinner", "portions": 2, "reference": ref}
        request = {"operation": "menu", "menu_ref": mp.menu_ref(menu), "idempotency_key": "add-" + str(day)}
        if edit:
            request.update(action="edit_slots", edits=[{"action": "add", **slot}])
        else:
            request.update(action="add_slot", slot_input=slot)
        result = self.app.handle(request)
        self.assertTrue(self.app.handle(request)["idempotent"])
        return result["menu"]

    def listing(self):
        return self.app.handle({"operation": "shopping_list"})

    def test_cooked_preparation_debits_only_once_and_history_remains_exact(self):
        menu = self.save(500)
        self.assertEqual(self.listing()["items"], [])
        self.outcome(menu)
        successor = self.add(menu, self.refs[1])
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 300)
        self.assertEqual(self.store.read()["menu_planning"]["history"][mp.lock_key(menu)], menu)
        self.add(successor, self.refs[2], 9, edit=True)
        restarted = Application(StateStore(self.store.directory, self.store.config), self.fixture.provider, None)
        row, = restarted.handle({"operation": "shopping_list"})["items"]
        self.assertEqual(read_quantity(row["quantity"]), 700)
        self.assertEqual(read_quantity(row["confirmed_pantry_quantity"]), 100)
        self.assertEqual(self.fixture.provider.calls, [])

    def test_exact_exhaustion_reopens_the_full_purchase(self):
        menu = self.save(400)
        self.outcome(menu)
        self.add(menu, self.refs[1], edit=True)
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 400)

    def test_aliases_share_only_compatible_dimensions_and_preserve_other_stock(self):
        carrot = self.fixture.save("Carrot", "carrot", "gulrot")
        count = self.fixture.save("Carrot sticks", "carrots", "carrots", amount=5, unit="stk")
        menu = self.fixture.menu(self.fixture.plan([carrot], available_ingredients=[
            {"item": "carrots", "quantity": "0.25", "unit": "kg"},
            {"item": "gulrøtter", "quantity": 250, "unit": "g"},
            {"item": "gulrot", "quantity": 3, "unit": "stk"},
            {"item": "ris", "quantity": 200, "unit": "g"}]))
        self.assertEqual(self.listing()["items"], [])
        self.outcome(menu)
        successor = self.add(menu, carrot, edit=True)
        successor = self.add(successor, count, 9)
        self.add(successor, self.refs[0], 10)
        self.assertEqual({(r["item"], r["unit"]): read_quantity(r["quantity"]) for r in self.listing()["items"]},
                         {("gulrot", "g"): 300, ("carrots", "count"): 2, ("ris", "g"): 200})

    def test_partial_answer_debits_only_its_allocation_and_keeps_future_include(self):
        menu = self.save(250, days=2)
        self.app.handle({"operation": "products", "action": "record_ingredients", "menu_ref": mp.menu_ref(menu),
                         "ingredient_decisions": [
                             {"source": {"collection": "dishes", "recipe_index": 0, "ingredient_index": 0},
                              "action": "have_quantity", "quantity": 100, "unit": "g"},
                             {"source": {"collection": "dishes", "recipe_index": 1, "ingredient_index": 0},
                              "action": "include"}]})
        self.outcome(menu)
        self.add(menu, self.refs[2], 9)
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 650)
        self.assertEqual(self.listing()["stock_check"]["items"][0]["answered_sources"], 1)

    def test_grouped_answer_replaces_the_old_request_total_after_cooking(self):
        menu = self.save(500)
        check = self.listing()["stock_check"]
        self.app.handle({"operation": "shopping_list", "action": "record_stock", "stock_ref": check["stock_ref"],
                         "stock_answers": [{"requirement_id": check["items"][0]["requirement_id"],
                                            "action": "have_quantity", "quantity": "0.1", "unit": "kg"}]})
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 300)
        self.outcome(menu)
        self.add(menu, self.refs[1])
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 400)

    def test_replan_supplies_fresh_stock_even_with_carried_history(self):
        menu = self.save(500, days=2)
        self.outcome(menu)
        prepared = self.app.handle({"operation": "menu", "action": "replan_prepare", "menu_ref": mp.menu_ref(menu),
            "remaining_dates": ["2026-09-08"], "planner_input": {"candidates": self.refs[2:],
                "available_ingredients": [{"item": "ris", "quantity": 120, "unit": "g"}]}})
        successor = self.app.handle({"operation": "menu", **prepared["apply_arguments"]})["menu"]
        self.add(successor, self.refs[1], 9)
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 680)

    def test_elapsed_unknown_reopens_stock_until_answered(self):
        menu = self.save(500)
        self.app._household_today = lambda state=None: date(2026, 9, 8)
        successor = self.add(menu, self.refs[1])
        listing = self.listing()
        self.assertEqual(listing["items"][0]["reason"], "stock_review_required_after_cooking")
        check = listing["stock_check"]
        self.assertEqual(check["pending_count"], 1)
        self.assertIsNone(check["items"][0]["remaining_quantity"])
        plan = self.app.handle({"operation": "products", "action": "prepare",
                                "menu_ref": mp.menu_ref(successor)})["product_plan"]
        self.assertEqual(plan["status"], "needs_input")
        self.assertEqual(self.fixture.provider.calls, [])
        self.app.handle({"operation": "shopping_list", "action": "record_stock", "stock_ref": check["stock_ref"],
                         "stock_answers": [{"requirement_id": check["items"][0]["requirement_id"],
                                            "action": "have_quantity", "quantity": 80, "unit": "g"}]})
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 320)

    def test_not_cooked_does_not_consume_stock(self):
        menu = self.save(400)
        self.outcome(menu, "mark_not_cooked")
        self.app._household_today = lambda state=None: date(2026, 9, 8)
        self.add(menu, self.refs[1])
        self.assertEqual(self.listing()["items"], [])

    def test_corrected_history_reopens_only_matching_stock_until_a_fresh_replan(self):
        first = self.save(400)
        self.outcome(first, "mark_not_cooked")
        self.app._household_today = lambda state=None: date(2026, 9, 8)
        second = self.add(first, self.refs[1])
        original = self.listing()
        self.assertEqual(original["items"], [])
        self.outcome(second)
        changed = self.listing()
        self.assertNotEqual(original["stock_check"]["stock_ref"], changed["stock_check"]["stock_ref"])
        self.assertEqual(changed["items"][0]["reason"], "stock_review_required_after_cooking")
        self.assertEqual(self.store.read()["menu"], second)
        plan = self.app.handle({"operation": "products", "action": "prepare",
                                "menu_ref": mp.menu_ref(second)})["product_plan"]
        self.assertEqual(plan["status"], "needs_input")
        self.assertEqual(self.fixture.provider.calls, [])
        third = self.add(second, self.refs[2], 9)
        self.assertEqual([r["reason"] for r in self.listing()["items"]], ["stock_review_required_after_cooking"] * 2)
        prepared = self.app.handle({"operation": "menu", "action": "replan_prepare", "menu_ref": mp.menu_ref(third),
            "remaining_dates": ["2026-09-09"], "planner_input": {"candidates": self.refs[2:],
                "available_ingredients": [{"item": "ris", "quantity": 120, "unit": "g"}]}})
        self.app.handle({"operation": "menu", **prepared["apply_arguments"]})
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 680)

    def test_confirmed_batch_is_debited_once_at_preparation_quantity(self):
        menu = self.save(900)
        batched = self.app.handle({"operation": "menu", "action": "edit_slots", "menu_ref": mp.menu_ref(menu),
            "idempotency_key": "batch", "edits": [{"action": "add", "date": "2026-09-08",
                "source_slot_id": menu["slots"][0]["slot_id"], "portions": 2}]})["menu"]
        self.outcome(batched, actual_batch={"prepared_portions": 4, "consumed_at_source": 2})
        self.add(batched, self.refs[1], 9, edit=True)
        self.assertEqual(read_quantity(self.listing()["items"][0]["quantity"]), 300)


class MergedDecisionTests(unittest.TestCase):
    def test_both_writers_validate_the_full_set_and_allow_updates_at_the_bound(self):
        case = shopping.ShoppingListTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.store.locked() as state:
            state["menu"]["dishes"] = [{"shopping_requirements": [
                {"item": "rice" if n < 512 else "beans", "quantity": 1, "unit": "g", "scalable": True}
                for n in range(start, start + 171)]} for start in (0, 171, 342)]

        def record(indices, action="include"):
            return case.app.handle({"operation": "products", "action": "record_ingredients", "menu_ref": case.ref,
                "ingredient_decisions": [{"action": action, "source": {"collection": "dishes",
                    "recipe_index": n // 171, "ingredient_index": n % 171}} for n in indices]})

        for start in range(0, 512, 64):
            record(range(start, start + 64))
        check = case.get()["stock_check"]
        beans = next(row for row in check["items"] if row["item"] == "beans")
        before = case.store.path.read_bytes()
        with self.assertRaisesRegex(HouseholdError, "bounded list"):
            record([512])
        with self.assertRaisesRegex(HouseholdError, "bounded list"):
            case.app.handle({"operation": "shopping_list", "action": "record_stock", "stock_ref": check["stock_ref"],
                             "stock_answers": [{"action": "include", "requirement_id": beans["requirement_id"]}]})
        self.assertEqual(case.store.path.read_bytes(), before)
        self.assertEqual(len(record([0], "have_all")["ingredient_decisions"]), 512)
        rice = next(row for row in case.get()["items"] if row["item"] == "rice")
        self.assertEqual(read_quantity(rice["quantity"]), 511)

"""A store chosen after planning inherits the frozen dishes and measured list."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import StateStore
from dots_mathem_planning import seed_planning_state
import install
from service import Application
from test_meal_concierge_planner import recipe


class MathemPlanningTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = {"provider": "none", "household": "Planning fixture"}
        state = self.home / "state"
        self.app = Application(StateStore(state, self.settings), None, None)
        install.write_json(self.home / "config.json", self.settings)
        install.write_json(self.home / "runtime.json", {
            "manager": "external", "home": str(self.home), "paths": {
                "state": str(state), "config": str(self.home / "config.json"), "socket": str(self.home / "run/sock")}})
        self.mathem = {**self.settings, "provider": "mathem"}
        self.destination = self.home / "staging"
        self.enterContext(patch("runtime_ownership.assert_no_legacy_service"))

    def test_seed_reopens_exact_recipe_menu_and_list_and_preserves_original(self):
        saved = self.app.handle({"operation": "recipes", "action": "save",
                                 "recipe": recipe("Fixture rice", "rice", ingredient="ris"),
                                 "idempotency_key": "planning-seed"})["recipe"]
        dishes = [{"recipe_ref": {"id": saved["id"], "revision": saved["revision"]}, "portions": 3}]
        self.app.handle({"operation": "menu", "action": "save", "menu": {
            "week": "2026-W50", "dishes": dishes,
            "schedule": [{"day": "2026-12-07", "meal": saved["name"], "portions": 3}]}})
        original = self.app.store.read()
        original_list = self.app.handle({"operation": "shopping_list"})
        seed_planning_state(self.home, self.destination, self.mathem)
        provider = Mock()
        provider.probe.return_value = {"server": "Mathem fixture"}
        shopping = Application(StateStore(self.destination, self.mathem), provider, None)
        result = shopping.handle({"operation": "shopping_list"})
        self.assertEqual(result["provider"], "mathem")
        self.assertEqual(result["menu_ref"], original_list["menu_ref"])
        self.assertEqual(result["items"], original_list["items"])
        self.assertEqual(shopping.recipes.get(saved["id"]), self.app.recipes.get(saved["id"]))
        self.assertEqual(shopping.store.read()["schedule"]["timezone"], "Europe/Stockholm")
        self.assertEqual(self.app.store.read(), original)
        with self.assertRaisesRegex(ValueError, "empty staging"):
            seed_planning_state(self.home, self.destination, self.mathem)

    def test_mismatched_household_never_creates_a_shopping_copy(self):
        self.app.recipes.search(limit=1)
        with self.assertRaisesRegex(ValueError, "original planning household name"):
            seed_planning_state(self.home, self.destination, {**self.mathem, "household": "Different"})
        self.assertFalse(self.destination.exists())

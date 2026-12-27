"""Exercise recipe evidence at the planner, save and persisted menu boundaries."""
from pathlib import Path
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import StateStore
from planner import PlannerError
from service import Application
import test_meal_concierge_pantry_selection as pantry


class GlutenMenuTests(unittest.TestCase):
    def setUp(self):
        self.fixture = pantry.PantrySelectionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app

    def tearDown(self):
        self.assertFalse(self.fixture.provider.calls)

    def set_allergy(self):
        self.app.handle({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": "gluten"}]}}})

    def restart(self):
        store = self.fixture.store
        return Application(StateStore(store.directory, store.config), self.fixture.provider, object())

    def dietary_reason(self, plan):
        reasons = plan["candidate_evaluations"][0]["hard_constraints"]["reasons"]
        return next(reason for reason in reasons if reason["code"] == "dietary_assessment")

    def test_wheat_flour_blocks_a_dinner_just_like_literal_gluten(self):
        self.set_allergy()
        for ingredient in ("hvetemel", "gluten"):
            with self.subTest(ingredient=ingredient):
                ref = self.fixture.save("Synthetic dinner", ingredient, ingredient)
                plan = self.fixture.plan([ref])
                self.assertEqual(plan["status"], "no_plan")
                self.assertIsNone(plan.get("save_ref"))
                reason = self.dietary_reason(plan)
                self.assertEqual(reason["status"], "fail")
                self.assertEqual(reason["detail"]["condition"], "conflict")
                self.assertTrue(reason["detail"]["blocked"])
                self.assertEqual(reason["detail"]["evidence"]["ingredients"], [ingredient])
        self.assertIsNone(self.fixture.store.read()["menu"])

    def test_named_fish_and_shellfish_block_the_corresponding_dinner(self):
        self.app.handle({"operation": "profile", "action": "update", "changes": {
            "diet": {"rules": [{"kind": "allergy", "term": term} for term in ("fisk", "skalldyr")]}}})
        for term, ingredient in (("fisk", "laksefilet"), ("skalldyr", "reker")):
            with self.subTest(term=term, ingredient=ingredient):
                plan = self.fixture.plan([self.fixture.save("Synthetic dinner", ingredient, ingredient)])
                self.assertEqual(plan["status"], "no_plan")
                reasons = plan["candidate_evaluations"][0]["hard_constraints"]["reasons"]
                conflicts = [r["detail"]["term"] for r in reasons
                             if r["code"] == "dietary_assessment" and r["detail"]["blocked"]]
                self.assertEqual(conflicts, [term])

    def test_plan_created_before_allergy_cannot_be_saved_after_update(self):
        ref = self.fixture.save("Synthetic dinner", "flour", "hvetemel")
        plan = self.fixture.plan([ref])
        self.set_allergy()
        with self.assertRaisesRegex(PlannerError, "stale"):
            self.fixture.menu(plan)
        self.assertIsNone(self.fixture.store.read()["menu"])

    def test_existing_dinner_is_reassessed_against_current_rules_after_restart(self):
        ref = self.fixture.save("Synthetic dinner", "flour", "hvetemel")
        menu = self.fixture.menu(self.fixture.plan([ref]))
        self.set_allergy()
        for app in (self.app, self.restart()):
            assessment = app.handle({"operation": "menu", "action": "assess"})["assessment"]
            self.assertFalse(assessment["ready"])
            self.assertEqual(assessment["issues"][0]["code"], "explicit_ingredient_conflict")
            finding, = assessment["dietary_assessments"]
            self.assertEqual(finding["condition"], "conflict")
            self.assertTrue(finding["blocked"])
            self.assertEqual(finding["evidence"]["ingredients"], ["hvetemel"])
        self.assertEqual(self.fixture.store.read()["menu"], menu)

    def test_ambiguous_evidence_stays_advisory_through_save_and_restart(self):
        self.set_allergy()
        ref = self.fixture.save("Synthetic dinner", "buckwheat", "bokhvete")
        plan = self.fixture.plan([ref])
        self.assertEqual(plan["status"], "planned")
        reason = self.dietary_reason(plan)
        self.assertEqual(reason["status"], "advisory")
        self.assertEqual(reason["detail"]["condition"], "unknown")
        self.assertFalse(reason["detail"]["blocked"])
        menu = self.fixture.menu(plan)
        self.assertEqual(menu["slots"][0]["meal_type"], "dinner")
        assessment = self.restart().handle({"operation": "menu", "action": "assess"})["assessment"]
        self.assertTrue(assessment["ready"])
        finding, = assessment["dietary_assessments"]
        self.assertEqual(finding["condition"], "unknown")
        self.assertEqual(finding["evidence"]["ingredients"], ["bokhvete"])
        self.assertFalse(finding["blocked"])
        self.assertTrue(finding["unknown"])


if __name__ == "__main__":
    unittest.main()

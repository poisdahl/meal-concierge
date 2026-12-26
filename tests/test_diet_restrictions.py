"""Profile and setup writes protect exclusions. Literal food names stay scoped."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError, StateStore
from dietary_assessment import assess, covered
from service import Application


class RestrictionWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = StateStore(Path(temp.name), {"provider": "none", "household": "Synthetic"})
        self.app = Application(self.store, None, None)
        self.rules = [{"kind": "allergy", "term": "egg"}, {"kind": "never_buy", "term": "smoked food"},
                      {"kind": "sensitivity", "term": "onion"},
                      {"kind": "allergy_or_sensitivity", "term": "almond"}]
        self.original = {"rules": self.rules, "allergies_or_sensitivities": ["milk"]}
        self.store.update_profile({"diet": self.original})

    def write(self, operation, diet, **arguments):
        if operation == "setup":
            return self.app.handle({"operation": "setup", "action": "apply", "keep_current": False,
                                    "changes": {"diet": diet, "portions": 5}, **arguments})
        return self.app.handle({"operation": "profile", "action": "update",
                                "changes": {"diet": diet, "meals": {"portions": 5}}, **arguments})

    def test_removal_or_downgrade_without_the_current_lists_rejects_the_whole_write(self):
        before = self.store.path.read_bytes()
        for op in ("setup", "profile"):
            for change in ({"rules": []}, {"allergies_or_sensitivities": []},
                           {"rules": [{"kind": "allergy", "term": "soy"}]},
                           *({"rules": [*self.rules[:i], {**rule, "kind": "preference"}, *self.rules[i + 1:]]}
                             for i, rule in enumerate(self.rules))):
                with self.subTest(op=op, change=change), self.assertRaisesRegex(HouseholdError, "expected_diet_restrictions"):
                    self.write(op, change)
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_addition_and_ordinary_list_replacement_keep_protected_rules(self):
        addition = {"kind": "allergy", "term": "soy"}
        change = {"rules": [*self.rules, addition, {"kind": "preference", "term": "sugar"}], "avoid": ["corn"]}
        self.write("profile", change)
        self.write("setup", change)
        revised = [{"kind": "allergy", "term": " EGG "}, *self.rules[1:], addition]
        self.write("setup", {"rules": revised, "avoid": []})
        saved = self.store.read()["profile"]["diet"]
        self.assertEqual(saved["rules"], revised)
        self.assertEqual(saved["allergies_or_sensitivities"], ["milk"])
        self.assertEqual(saved["avoid"], [])

    def test_stale_or_partial_snapshots_cannot_overwrite_newer_rules(self):
        self.store.update_profile({"diet": {"allergies_or_sensitivities": ["milk", "soy"]}})
        before = self.store.path.read_bytes()
        for op in ("profile", "setup"):
            for expected in (self.original, {"rules": self.rules}, True, {}):
                with self.subTest(op=op, expected=expected), self.assertRaisesRegex(HouseholdError, "expected_diet_restrictions"):
                    self.write(op, {"rules": []}, expected_diet_restrictions=expected)
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_explicit_replacement_from_both_mcp_tools_and_scoped_reset(self):
        import mcp_server

        def local(operation, **arguments):
            return self.app.handle({"operation": operation, **arguments})

        with patch.object(mcp_server, "service_rpc", local):
            for operation in ("setup", "profile"):
                current = self.app.handle({"operation": operation, "action": "show"})
                diet = current["current" if operation == "setup" else "profile"]["diet"]
                expected = {key: diet[key] for key in self.original}
                change = {"rules": self.rules[1:]} if operation == "setup" else {"allergies_or_sensitivities": []}
                tool = getattr(mcp_server, "meal_concierge_" + operation)
                tool(changes={"diet": change}, expected_diet_restrictions=expected,
                     **({"action": "apply", "keep_current": False} if operation == "setup" else {"action": "update"}))
        saved = self.store.read()["profile"]["diet"]
        self.assertEqual(saved["rules"], self.rules[1:])
        self.assertEqual(saved["allergies_or_sensitivities"], [])
        reset = self.app.handle({"operation": "profile", "action": "reset", "paths": ["diet.rules"]})
        self.assertEqual(reset["previous_values"]["diet.rules"], self.rules[1:])
        self.assertEqual(reset["profile"]["diet"]["rules"], [])


class NutNameTests(unittest.TestCase):
    def finding(self, term, name, *, evidence=None, ingredient=None, kind="allergy"):
        profile = {"diet": {"rules": [{"kind": kind, "term": term}]}}
        item = {"product_ref": 1, "name": name, "dietary_evidence": evidence or {}}
        if ingredient is not None:
            item["ingredients"] = [{"item": ingredient}]
        return assess(profile, item, recipe=ingredient is not None)[0]

    def test_generic_and_specific_terms_across_recipe_and_product_evidence(self):
        for specific, food in (("cashew", "cashewnøtter"), ("almonds", "mandlar"), ("hazelnut", "hasselnøtt"),
                               ("walnuts", "valnötter"), ("pistasj", "pistachios"), ("pecan", "pekannöt"),
                               ("paranøtter", "Brazil nuts"), ("macadamia", "macadamianøtter")):
            for term in ("nøtter", "nuts", "nötter", specific):
                with self.subTest(term=term, food=food):
                    self.assertTrue(self.finding(term, food)["blocked"])
                    self.assertTrue(self.finding(term, "Dish", ingredient=food, kind="never_buy")["blocked"])
                    for field in ("ingredients", "allergens", "may_contain"):
                        finding = self.finding(term, "Nut-free", evidence={field: [food]})
                        self.assertTrue(finding["blocked"])

    def test_negation_ambiguous_words_and_unrelated_specific_names_stay_unknown(self):
        for term, food in (("nuts", "without cashew nuts"), ("nuts", "cashew nut-free"), ("nøtter", "uten mandler"),
                           ("nøtter", "nøttefri cashewnøtter"), ("nötter", "nötfri mandel"), ("nuts", "nutmeg"),
                           ("nuts", "coconut"), ("nuts", "peanuts"), ("nøtter", "muskatnøtt"),
                           ("nötter", "Köttfärs av nöt och fläsk"), ("walnut", "cashews"),
                           ("cashew", "hazelnuts"), ("peanut", "almonds")):
            with self.subTest(term=term, food=food):
                self.assertEqual(self.finding(term, food)["condition"], "unknown")
                self.assertEqual(self.finding(term, "Dish", ingredient=food)["condition"], "unknown")

    def test_new_positive_evidence_overrides_free_label_and_past_unknown_permission(self):
        finding = self.finding("nuts", "Nut-free", evidence={
            "allergen_free_from": ["nuts"], "search_observation": {"may_contain": "cashews"}})
        self.assertEqual(finding["condition"], "conflict")
        permission = {"term": "nuts", "kind": "allergy", "condition": "unknown", "product_ref": 1,
                      "accepted": True, "notify": True}
        self.assertFalse(covered({"diet": {"uncertainty_permissions": [permission]}}, finding))


class MuseDietaryReviewTests(unittest.TestCase):
    def setUp(self):
        from clients.muse import ProtectedMuseApplication
        from test_meal_concierge_recurring_dietary import RecurringDietaryTests
        case = RecurringDietaryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.shop, self.browser = case.provider, case.browser
        self.shop.terminal_failure = None
        self.app = ProtectedMuseApplication(case.store, self.shop, self.browser)
        self.app.handle({"operation": "profile", "action": "update", "changes": {"diet": {
            "rules": [{"kind": "allergy", "term": "nuts"}, {"kind": "allergy", "term": "milk"}]}}})

    def checkout(self, action, **params):
        return self.app.handle({"operation": "checkout", "action": action, **params})

    def test_review_pages_and_confirmation_use_core_evidence_checks(self):
        token = self.checkout("prepare")["confirmation_id"]
        first = self.checkout("review_findings", confirmation_id=token, limit=1)
        self.assertNotIn("assessment_digest", first)
        with self.assertRaisesRegex(HouseholdError, "previous review page"):
            self.checkout("review_findings", confirmation_id=token, offset=1)
        final = self.app.handle(first["next_action"])
        with self.assertRaisesRegex(HouseholdError, "dietary review changed"):
            self.checkout("confirm", confirmation_id=token, dietary_review_digest="stale")
        self.assertEqual(self.browser.checkout_clicks, 0)
        result = self.checkout("confirm", confirmation_id=token, dietary_review_digest=final["assessment_digest"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_only_confirm_accepts_review_ids_and_only_for_the_exact_findings(self):
        prepared = self.checkout("prepare")
        token = prepared["confirmation_id"]
        ids = [f["finding_id"] for f in prepared["summary"]["dietary_assessment"]["findings"]]
        for action in ("prepare", "review_findings", "reconcile"):
            with self.subTest(action=action), self.assertRaisesRegex(HouseholdError, "manual new-order"):
                self.checkout(action, dietary_review=ids)
        with self.assertRaisesRegex(HouseholdError, "current-summary"):
            self.checkout("confirm", confirmation_id=token, dietary_review=["stale"])
        self.assertTrue(self.checkout("confirm", confirmation_id=token, dietary_review=ids[:1])["dietary_review_required"])
        self.assertEqual(self.browser.checkout_clicks, 0)
        self.assertTrue(self.checkout("confirm", confirmation_id=token, dietary_review=ids)["confirmed"])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_even_a_reviewed_digest_cannot_override_a_known_conflict(self):
        self.shop.evidence = {"allergens": ["cashews"]}
        prepared = self.checkout("prepare")
        assessment = prepared["summary"]["dietary_assessment"]
        result = self.checkout("confirm", confirmation_id=prepared["confirmation_id"],
                               dietary_review_digest=assessment["assessment_digest"])
        self.assertTrue(result["dietary_review_required"])
        self.assertTrue(result["findings"][0]["blocked"])
        self.assertEqual(self.browser.checkout_clicks, 0)

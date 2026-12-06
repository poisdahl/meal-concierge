"""A native Mathem catalog hit can recover exact public recipe evidence on a Dot."""
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import StateStore
from dots_mathem import MathemApplication
from recipe_import_sources import RecipeImportSourceError
from recipe_sources import provider_recipe_candidates
from recipes import RecipeError
from service import Application


class MathemHostRecipeTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = StateStore(state, {"provider": "mathem", "household": "Synthetic Mathem"})
        self.provider = Mock()
        self.provider.probe.return_value = {"server": "Mathem fixture"}
        self.app = MathemApplication(self.store, self.provider, None)
        self.url = "https://www.mathem.se/se/recipes/42-rissoppa/"
        card = provider_recipe_candidates("mathem", {"recipes": [
            {"id": 42, "name": "Rissoppa", "url": self.url}]}, 1)[0]
        self.ref = self.app.recipes.persist_discovery(card)["discovery_ref"]
        self.transcript = {
            "kind": "host_web_transcript",
            "attribution": {"url": self.url, "publisher": "Mathem", "title": "Rissoppa"},
            "pages": [{"page": 1, "text": "Rissoppa\nPortioner: 4\n200 g ris\n2 msk Olivolja\nKoka riset."}],
            "interpretation": {"name": "Rissoppa", "yield": {"page": 1, "quote": "Portioner: 4"},
                               "ingredients": [{"page": 1, "quote": "200 g ris"}, {"page": 1, "quote": "2 msk Olivolja"}],
                               "steps": [{"page": 1, "quote": "Koka riset."}]}}
        self.decision = {"storage": "full", "basis": "private_use", "evidence": "Synthetic private test recipe."}

    def detail(self, app, **fields):
        return app.handle({"operation": "recipes", "action": "detail", "discovery_ref": self.ref, **fields})

    def test_native_dns_recovery_yields_a_measured_attributed_recipe(self):
        with patch("recipe_import_sources.socket.getaddrinfo", side_effect=socket.gaierror("DNS unavailable")):
            required = self.detail(self.app, response_view="agent")
            self.assertEqual((required["status"], required["url"]), ("host_page_required", self.url))
            self.assertIn("publisher Mathem", required["next"])
            self.assertLess(required["next"].index("public page reader"), required["next"].index("browser only if"))
            missing = self.detail(self.app, transcript=self.transcript)
            self.assertEqual(missing["status"], "storage_decision_required")
            observed = self.detail(self.app, transcript=self.transcript, storage_decision=self.decision)
        self.assertEqual(observed["catalog_discovery_ref"], self.ref)
        self.assertNotEqual(observed["discovery_ref"], self.ref)
        self.assertFalse(observed["capabilities"]["native_cart_expansion"])
        recipe = observed["recipe"]
        self.assertEqual((recipe["source_provider"], recipe["source"]["kind"]), ("mathem", "host_web_transcript"))
        self.assertEqual(recipe["source"]["original"]["url"], self.url)
        self.assertEqual((recipe["portions"], recipe["portions_evidence"]["basis"]), (4, "source"))
        self.assertNotIn("_store_product_hint", recipe["ingredients"][0])
        plan = self.app.handle({"operation": "menu", "action": "plan", "planner_input": {
            "selection_mode": "agent", "days": [1], "portions": 2,
            "candidates": [{"discovery_ref": observed["discovery_ref"]}]}})["plan"]
        self.assertEqual(plan["status"], "planned", plan)
        self.app.handle({"operation": "menu", "action": "save", "planner_ref": plan["save_ref"]})
        items = self.app.handle({"operation": "shopping_list"})["items"]
        self.assertEqual({row["item"]: row["display_amount"] for row in items}, {"ris": "100 g", "olivenolje": "15 ml"})

    def test_recovery_respects_provider_scope_source_identity_and_access_denials(self):
        managed = Application(self.store, self.provider, None)
        attribution = self.transcript["attribution"]
        interpretation = self.transcript["interpretation"]
        with patch("recipe_import_sources.socket.getaddrinfo", side_effect=socket.gaierror("DNS unavailable")):
            with self.assertRaisesRegex(RecipeError, "unavailable"):
                self.detail(managed, transcript=self.transcript, storage_decision=self.decision)
            for change, reason in (
                ({"attribution": {**attribution, "url": self.url.replace("42-", "43-")}}, "exact Mathem"),
                ({"attribution": {**attribution, "publisher": "Oda"}}, "exact Mathem"),
                ({"interpretation": {**interpretation, "yield": {"page": 1, "quote": "4"}}}, "person servings"),
                ({"interpretation": {**interpretation, "ingredients": [
                    {"page": 1, "quote": "200 g ris", "_store_product_hint": {"product_id": "99"}}]}}, "page and quote"),
            ):
                with self.subTest(reason=reason), self.assertRaisesRegex(RecipeError, reason):
                    self.detail(self.app, transcript={**self.transcript, **change}, storage_decision=self.decision)
        with patch("retailer_recipes._fetch_retail_webpage", side_effect=RecipeImportSourceError("HTTP 403")):
            with self.assertRaisesRegex(RecipeError, "unavailable"):
                self.detail(self.app, transcript=self.transcript, storage_decision=self.decision)

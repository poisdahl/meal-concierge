"""Synthetic Dots enrollment, published recipe detail, planning and shopping-list handoff."""
from argparse import Namespace
from contextlib import nullcontext
from datetime import datetime, timezone
import io
import json
import socket
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_identity
from core import StateStore
import dots_oda_recipes
import foreground
import hosted_oda
import hosted_oda_menu
import install
import service
import test_meal_concierge_retailer_recipes as retailer


class DotsOdaRecipesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.build = {"format": 1, "identity_status": "recorded", "source_commit": "a"*40, "source_sha256": "b"*64,
                      "installed_runtime_sha256": "c"*64, "source_modified": False}
        self.plugin = "plugin_asdk_app_" + "a" * 32
        self.plan, self.plan_release = self.install_home("weekly planner", "none")
        self.shop, self.shop_release = self.install_home("My Oda household", "oda")
        self.fixture = retailer.RetailerPublicDetailTests()
        self.enterContext(patch.object(service, "BUILD_IDENTITY", self.build))
        self.enterContext(patch.object(install, "data_ownership", side_effect=lambda _: nullcontext()))
        self.enterContext(patch("runtime_rollback.note_runtime_open"))

    def install_home(self, name, provider):
        home = self.root / name
        state, program = home / "state", self.root / (name + "-program")
        state.mkdir(parents=True, mode=0o700)
        home.chmod(0o700)
        release = program / "release"
        release.mkdir(parents=True)
        (release / "venv").mkdir()
        (program / "current").symlink_to(release)
        install.write_json(program / "owner.json", {"home": str(home)})
        install.write_json(release / build_identity.MANIFEST, self.build)
        meta = {"manager": "external", "home": str(home), "code_root": str(program), "release": str(release),
                "runtime_identity": self.build, "paths": {"state": str(state), "config": str(home / "config.json"),
                                                          "socket": str(home / "s.sock")}}
        settings = {"household": name, "provider": provider}
        if provider == "oda":
            link = ("app://-/plugins/dev-" + "b" * 32 + "@created-by-me-remote"
                    "?directoryTab=personal&remoteMarketplaceName=created-by-me-remote&pluginName=" + self.plugin + "&hostId=local")
            settings["hosted_oda_plugin"] = meta["hosted_oda_plugin"] = install.oda_plugin_argument(link)
        install.write_json(home / "runtime.json", meta)
        install.write_json(home / "config.json", settings)
        StateStore(state, settings)
        from recipes import RecipeStore
        RecipeStore(state / "recipes.sqlite3", name).search(limit=1)
        return home, release

    def execute(self, home, release, action, body=None, **params):
        options = Namespace(action=action, home=home, image_output=None, delivery_output=None,
                            request_id=params.pop("request_id", str(uuid.uuid4())), **params)
        with (patch.object(foreground, "SOURCE", release), patch("sys.prefix", str(release / "venv")),
              patch("sys.stdin", new=type("Input", (), {"buffer": io.BytesIO(json.dumps(body).encode())})())):
            return foreground.execute(options)[0]

    def call(self, op, action, **fields):
        return self.execute(self.plan, self.plan_release, "call",
                            {"operation": op, "action": action, "response_view": "full", **fields})

    def read_shop(self, request, result, *, home=None, release=None):
        home, release = home or self.shop, release or self.shop_release
        identifier = str(uuid.uuid4())
        pending = self.execute(home, release, "call", request, request_id=identifier)
        frame = pending["hosted_request"]
        reply = {k: frame[k] for k in ("read_id", "plugin_id", "tool", "arguments")}
        reply.update(observed_at=datetime.now(timezone.utc).isoformat())
        reply[frame["reply_result_field"]] = result
        ending = self.execute(home, release, "complete-hosted", reply, request_id=identifier)
        self.assertTrue(ending["ok"], ending)
        return identifier, ending["result"]

    def cart_receipt(self, **locations):
        breakdown = dict.fromkeys(hosted_oda.BREAKDOWN_FIELDS, "0.00")
        return self.read_shop(hosted_oda.CART_REQUEST, {"groups": [], "productQuantityCount": 0, "totalGrossAmount": "0.00",
                              "totalBreakdown": breakdown, "url": "https://oda.com/no/cart/"}, **locations)[0]

    def bind(self, receipt, enable, hosted=None):
        return self.execute(self.plan, self.plan_release, "oda-recipes-bind", hosted_home=hosted or self.shop,
                            receipt=receipt, enable_recipes=enable)

    def search(self, sources=None, *, query="middag"):
        sources = sources or [self.fixture.source("oda")]
        return self.read_shop({"operation": "catalog", "action": "recipes", "query": query, "limit": len(sources)}, {
            "hasMore": False, "recipes": [{"id": int(s["source"]["external_id"]), "title": s["name"],
                                           "url": s["source"]["url"]} for s in sources]})

    def test_installed_cart_receipt_needs_a_planning_bind_to_enable_oda_recipes(self):
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda", "recipe_sources": {"oda": False}})
        receipt = self.cart_receipt()

        def status():
            return self.call("setup", "show")["result"]["store_readiness"]

        self.assertEqual(self.execute(self.shop, self.shop_release, "tools")["plugin_id"], self.plugin)
        unpaired = self.execute(self.plan, self.plan_release, "tools")["oda_recipe_source"]
        self.assertIn("complete-hosted", unpaired["next"])
        self.assertNotIn("plugin_id", unpaired)
        pending = status()
        self.assertEqual(pending["connection_check"]["pairing"], "unpaired")
        self.assertEqual(pending["recipe_source"]["status"], "pairing_pending")
        self.assertIn("complete-hosted", pending["connection_check"]["next_action"])
        self.assertIn("oda-recipes-bind", pending["connection_check"]["next_action"])
        bound = self.bind(receipt, False)
        self.assertFalse(bound["recipe_source_enabled"])
        self.assertIn("changes.recipe_sources.oda=true", bound["next"])
        linked = self.execute(self.plan, self.plan_release, "tools")["oda_recipe_source"]
        self.assertEqual((linked["status"], linked["hosted_home"], linked["plugin_id"]), ("verified", str(self.shop), self.plugin))
        self.assertEqual(status()["recipe_source"]["status"], "disabled")
        bound = self.bind(receipt, True)
        self.assertTrue(bound["recipe_source_enabled"])
        self.assertIn("recipes oda_candidates", bound["next"])
        ready = status()
        self.assertEqual(ready["connection_check"]["pairing"], "verified")
        self.assertEqual(ready["recipe_source"]["status"], "enabled")
        self.assertIn("recipes oda_candidates", ready["recipe_source"]["next_action"])
        self.shop.rename(self.root / "detached-shop")
        damaged = self.execute(self.plan, self.plan_release, "tools")["oda_recipe_source"]
        self.assertEqual(damaged["status"], "unavailable")
        self.assertNotIn("hosted_home", damaged)
        self.assertNotIn("plugin_id", damaged)
        self.assertEqual(status()["recipe_source"]["status"], "requires_recovery")

    def test_busy_hosted_home_keeps_the_same_pair_until_a_fresh_read(self):
        from runtime_ownership import file_lock

        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda", "recipe_sources": {"oda": True}})
        receipt = self.cart_receipt()
        self.bind(receipt, True)
        original = (self.plan / dots_oda_recipes.PAIR).read_bytes()
        with file_lock(self.shop / ".installer.lock"):
            tools = self.execute(self.plan, self.plan_release, "tools")
            self.assertEqual(tools["oda_recipe_source"]["status"], "busy")
            self.assertNotIn("bind_command", tools["oda_recipe_source"])
            self.assertNotIn("details link", tools["oda_setup"])
            pending = self.call("setup", "show")["result"]
            readiness = pending["store_readiness"]
            self.assertEqual(readiness["connection_check"]["pairing"], "busy")
            self.assertEqual(readiness["recipe_source"]["status"], "busy")
            self.assertNotIn("oda-recipes-bind", pending["guide"]["oda_on_this_dot"])
            self.assertNotIn("existing_library_recovery", readiness["shopping_storage"])
            queried = self.call("recipes", "discover", source="oda", query="middag", projection="summary")
            self.assertIn("Another command", queried["result"]["sources"][0]["reason"])
            self.assertIn("Another command", self.call("recipes", "oda_candidates")["error"])
            self.assertEqual(self.bind(receipt, True)["status"], "busy")
        restored = self.execute(self.plan, self.plan_release, "tools")["oda_recipe_source"]
        self.assertEqual((restored["status"], restored["request_id"]), ("verified", receipt))
        self.assertEqual((self.plan / dots_oda_recipes.PAIR).read_bytes(), original)
        with patch.object(install, "completed_manifest", side_effect=RuntimeError("synthetic manifest error")):
            damaged = dots_oda_recipes.pair_status(self.plan, self.plan / "state", self.build)
            self.assertEqual(damaged["status"], "unavailable")

    def test_readiness_recovers_the_existing_shopping_journal_after_local_metadata_loss(self):
        import hosted_oda_cart as cart
        import hosted_oda_library_cart as shopping

        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda"})
        self.bind(self.cart_receipt(), False)

        def readiness():
            return self.call("setup", "show")["result"]["store_readiness"]

        empty = readiness()["shopping_storage"]
        self.assertEqual(empty["status"], "requires_registration")
        self.assertIn("--planning-home", empty["next_action"])
        self.assertIn("known first enrollment", empty["next_action"])
        self.assertIn("If custody is unknown at first enrollment, ask once", empty["next_action"])
        self.assertIn("fresh scratch directory cannot establish first use", empty["next_action"])
        recovery = empty["existing_library_recovery"]
        self.assertIn("library-shopping-bind FILE_ID --registration-file PRIVATE_KEY_FILE", recovery)
        self.assertIn("--checkpoint-file", recovery)
        self.assertIn("confirmed published v2", recovery)
        self.assertIn("clean hosted Oda home", recovery)
        self.assertIn("original version-zero seed", recovery)

        state = self.shop / "state"
        program = shopping.program_identity({**self.build, "dependencies_sha256": "f" * 64,
                                             "python": "3.12.12", "interface_version": 1})
        binding = shopping.new_binding("libfile_fixture", "d" * 64, "e" * 64, program)
        install.write_json(state / cart.LIBRARY_BINDING, binding)
        interrupted = readiness()["shopping_storage"]
        self.assertIn("pending local registration", interrupted["next_action"])
        self.assertIn("--planning-home only if originally selected", interrupted["next_action"])
        self.assertNotIn("existing_library_recovery", interrupted)

        install.write_json(state / cart.GENERATION_NAME, shopping.ownership_marker(binding))
        (state / cart.LIBRARY_BINDING).unlink()
        marker_only = readiness()["shopping_storage"]
        self.assertEqual(marker_only, {"status": "requires_recovery", "command": "library-shopping-bind",
                                      "next_action": recovery})
        install.write_json(state / cart.LIBRARY_BINDING, {**binding, "file": "libfile_other"})
        self.assertEqual(readiness()["shopping_storage"], marker_only)
        for damaged in ({"registration": None}, {"version": "0"}, {"retired": "false"}):
            with self.subTest(damaged=damaged):
                install.write_json(state / cart.LIBRARY_BINDING, {**binding, **damaged})
                self.assertEqual(readiness()["shopping_storage"], marker_only)
        self.shop.rename(self.root / "detached-shop")
        missing = readiness()
        self.assertEqual(missing["connection_check"]["pairing"], "unavailable")
        self.assertEqual(missing["shopping_storage"]["status"], "not_checked")
        self.assertEqual(recovery, missing["shopping_storage"]["existing_library_recovery"])
        self.assertIn("original hosted workspace", missing["shopping_storage"]["next_action"])
        self.assertIn("already open", missing["shopping_storage"]["next_action"])
        self.assertIn("Keep the saved planning pairing", missing["connection_check"]["next_action"])

    def test_mixed_exact_refs_reopen_as_measured_list_and_feed_oda_shopping(self):
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda"})
        self.call("setup", "apply", keep_current=True)
        self.assertTrue(self.bind(self.cart_receipt(), True)["recipe_source_enabled"])
        self.assertEqual(self.execute(self.plan, self.plan_release, "tools")["oda_recipe_source"]["status"], "verified")
        originals = [{"name": f"Fixture dinner {i}", "source": {"external_id": str(i),
                      "url": f"https://oda.com/no/recipes/{i}-fixture/"}} for i in range(101, 107)]
        search, page = self.search(originals)
        refs = self.call("recipes", "oda_candidates", receipt=search, catalog=page)
        self.assertTrue(refs["ok"], refs)
        self.assertFalse(refs["result"]["exhausted"])
        self.assertIsNone(refs["result"]["next_cursor"])
        cached = self.call("recipes", "discover", source="oda", query="middag", projection="summary",
                           limit=len(originals))
        self.assertEqual([r["discovery_ref"] for r in cached["result"]["recipes"]],
                         [r["discovery_ref"] for r in refs["result"]["candidates"]])
        details = []
        for card, source in zip(refs["result"]["candidates"], originals, strict=True):
            with patch("retailer_recipes._fetch_retail_webpage",
                       return_value=self.fixture.fetched(source, ingredients=["200 g ris"])):
                detail = self.call("recipes", "detail", discovery_ref=card["discovery_ref"])["result"]
            self.assertEqual(detail["recipe"]["source_provider"], "oda")
            self.assertEqual(detail["recipe"]["source"]["url"], source["source"]["url"])
            details.append(detail)
        url = "https://www.matprat.no/fixture-independent/"
        published = self.fixture.response({"name": "Independent dinner", "source": {"url": url}},
                                          yield_text="4 porsjoner", ingredients=["100 g ris"])
        published.update(requires_interpretation=False, source_sha256="d"*64)
        with patch("recipe_operations.fetch_public_webpage", return_value=published):
            independent = self.call("recipes", "import", source_kind="url", url=url, storage_decision={
                "storage": "full", "basis": "private_use", "evidence": "Synthetic authored test material for this household."})["result"]
        plan = self.call("menu", "plan", planner_input={"selection_mode": "agent", "days": list(range(1, 8)), "portions": 2,
                    "candidates": [{"discovery_ref": row["discovery_ref"]} for row in [*details, independent]]})["result"]["plan"]
        self.assertEqual(plan["status"], "planned", plan)
        saved = self.call("menu", "save", planner_ref=plan["save_ref"])["result"]["menu"]
        self.assertEqual(self.call("menu", "get")["result"]["menu"]["menu_id"], saved["menu_id"])
        rows = self.call("shopping_list", "get")["result"]["items"]
        self.assertEqual([(row["item"], row["display_amount"]) for row in rows], [("ris", "650 g")])
        state = StateStore(self.plan / "state", {"provider": "none", "household": self.plan.name}).read()
        source = hosted_oda_menu.menu_source(state, str(self.plan))
        self.assertEqual(source["requirements"][0]["quantity"], {"numerator": 650, "denominator": 1})
        self.assertEqual(state["provider"], "none")
        self.shop.rename(self.root / "offline-shop")
        self.assertEqual(self.call("menu", "get")["result"]["menu"]["menu_id"], saved["menu_id"])
        self.assertEqual(self.call("shopping_list", "get")["result"]["items"], rows)
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog=page)["ok"])

    def dns_card(self):
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda"})
        self.call("setup", "apply", keep_current=True)
        self.bind(self.cart_receipt(), True)
        url = "https://oda.com/no/recipes/101-risrett/"
        search, page = self.search([{"name": "Risrett", "source": {"external_id": "101", "url": url}}])
        card = self.call("recipes", "oda_candidates", receipt=search, catalog=page)["result"]["candidates"][0]
        transcript = {"kind": "host_web_transcript", "attribution": {"url": url, "publisher": "Oda", "title": "Risrett"},
                      "pages": [{"page": 1, "text": "Risrett\nPorsjoner: 4\n200 g ris\nKok risen."}],
                      "interpretation": {"name": "Risrett", "language": "nb",
                                         "yield": {"page": 1, "quote": "Porsjoner: 4"},
                                         "ingredients": [{"page": 1, "quote": "200 g ris"}],
                                         "steps": [{"page": 1, "quote": "Kok risen."}]}}
        decision = {"storage": "full", "basis": "private_use", "evidence": "Synthetic publisher text for a private test."}
        return card["discovery_ref"], transcript, decision

    def test_dns_failure_recovers_exact_oda_page_as_a_measured_plannable_transcript(self):
        ref, transcript, decision = self.dns_card()
        with patch("recipe_import_sources.socket.getaddrinfo", side_effect=socket.gaierror("unavailable")):
            required = self.call("recipes", "detail", discovery_ref=ref, response_view="agent")["result"]
            self.assertEqual(required["status"], "host_page_required")
            self.assertEqual(required["discovery_ref"], ref)
            self.assertEqual(required["url"], transcript["attribution"]["url"])
            guidance = required["next"]
            self.assertLess(guidance.index("public page reader"), guidance.index("browser only if"))
            self.assertIn("reader is unavailable or its page is incomplete", guidance)
            self.assertIn("host_web_transcript", guidance)
            missing = self.call("recipes", "detail", discovery_ref=ref, transcript=transcript,
                                response_view="agent")["result"]
            self.assertEqual(missing["status"], "storage_decision_required")
            self.assertFalse(missing["persisted"])
            request = {"operation": "recipes", "action": "detail", "discovery_ref": ref,
                       "transcript": transcript, "storage_decision": decision}
            shown = self.execute(self.plan, self.plan_release, "call", request)["result"]
            detail = self.execute(self.plan, self.plan_release, "call", {**request, "response_view": "full"})["result"]
        self.assertEqual(shown["projection"], "agent")
        self.assertEqual(shown["catalog_discovery_ref"], ref)
        self.assertNotEqual(shown["discovery_ref"], ref)
        self.assertEqual(shown["discovery_ref"], detail["discovery_ref"])
        self.assertEqual(shown["source"]["original"]["url"], required["url"])
        self.assertEqual(shown["source_context"], {"kind": "host_web_transcript", "source_mode": "host_transcript",
                                                   "attribution_status": "declared"})
        self.assertEqual(shown["capabilities"], {"recipe_detail": "host_read_publisher_page",
                                                 "native_portion_selection": False, "native_cart_expansion": False})
        self.assertTrue(shown["readiness"]["scaling_ready"])
        self.assertEqual(shown["original_portions"], 4)
        ingredient = shown["ingredients"]["items"][0]
        self.assertEqual(ingredient["display_amount"], "200 g")
        self.assertNotIn("_store_product_hint", ingredient)
        recipe = detail["recipe"]
        self.assertEqual(recipe["source_provider"], "oda")
        self.assertEqual(recipe["source"]["kind"], "host_web_transcript")
        self.assertIsNone(recipe["source"]["url"])
        self.assertEqual(recipe["source"]["original"]["url"], required["url"])
        self.assertEqual((recipe["portions"], recipe["portions_evidence"]["basis"]), (4, "source"))
        self.assertNotIn("_store_product_hint", recipe["ingredients"][0])
        self.assertEqual(recipe["rights"]["storage_decision"], decision)
        self.assertEqual(detail["import_report"]["source_context"]["attribution_status"], "declared")
        plan = self.call("menu", "plan", planner_input={"selection_mode": "agent", "days": [1], "portions": 2,
                         "candidates": [{"discovery_ref": shown["discovery_ref"]}]})["result"]["plan"]
        self.assertEqual(plan["status"], "planned", plan)
        self.call("menu", "save", planner_ref=plan["save_ref"])
        items = self.call("shopping_list", "get")["result"]["items"]
        self.assertEqual([(row["item"], row["display_amount"]) for row in items], [("ris", "100 g")])

    def test_dns_recipe_fallback_rejects_wrong_source_evidence_and_access_denial(self):
        ref, transcript, decision = self.dns_card()
        fields = transcript["interpretation"]
        original = transcript["attribution"]
        with patch("recipe_import_sources.socket.getaddrinfo", side_effect=socket.gaierror("unavailable")):
            for change, message in [
                ({"attribution": {**original, "url": "https://oda.com/no/recipes/102-risrett/"}}, "exact Oda"),
                ({"attribution": {**original, "title": "Annen rett"}}, "exact Oda"),
                ({"attribution": {**original, "publisher": "Mathem"}}, "exact Oda"),
                ({"interpretation": {**fields, "name": "Annen rett"}}, "exact Oda"),
                ({"interpretation": {**fields, "yield": {"page": 1, "quote": "4"}}}, "person servings"),
                ({"interpretation": {**fields, "yield": {"page": 1, "quote": "Porsjoner: 6"}}}, "absent"),
                ({"pages": [{"page": 1, "text": "Incomplete", "issue": "Access denied"}]}, "complete"),
            ]:
                with self.subTest(change=change):
                    rejected = self.call("recipes", "detail", discovery_ref=ref,
                                         transcript={**transcript, **change}, storage_decision=decision)
                    self.assertFalse(rejected["ok"])
                    self.assertIn(message, rejected["error"])
            for rights in ({"storage": "link_only"}, {**decision, "basis": "own_recipe"}):
                rejected = self.call("recipes", "detail", discovery_ref=ref, transcript=transcript, storage_decision=rights)
                self.assertFalse(rejected["ok"])
        from recipe_import_sources import RecipeImportSourceError
        with patch("retailer_recipes._fetch_retail_webpage", side_effect=RecipeImportSourceError("source request failed with HTTP 403")):
            denied = self.call("recipes", "detail", discovery_ref=ref, transcript=transcript, storage_decision=decision)
            self.assertFalse(denied["ok"])
            self.assertNotIn("host_page_required", denied["error"])

    def test_only_original_paired_receipts_and_enabled_source_can_be_used(self):
        search, page = self.search()
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog=page)["ok"])
        with self.assertRaisesRegex(ValueError, "original Oda receipt"):
            self.bind(search, True)
        cart = self.cart_receipt()
        self.assertFalse(self.bind(cart, False)["recipe_source_enabled"])
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog=page)["ok"])
        self.bind(cart, True)
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog={**page, "query":"different"})["ok"])
        other, release = self.install_home("second Oda household", "oda")
        wrong = self.cart_receipt(home=other, release=release)
        with self.assertRaisesRegex(ValueError, "household changed"):
            self.bind(wrong, True, other)
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=wrong, catalog=page)["ok"])
        current = self.call("setup", "show")["result"]["current"]["recipe_sources"]
        self.call("setup", "apply", keep_current=False, changes={"recipe_sources": {**current, "oda": False}})
        self.assertFalse(self.bind(cart, False)["recipe_source_enabled"])
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog=page)["ok"])

        self.bind(cart, True)
        selected = self.call("setup", "apply", keep_current=False, changes={"store_choice": "mathem"})
        self.assertTrue(selected["ok"], selected)
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=search, catalog=page)["ok"])
        with self.assertRaisesRegex(ValueError, "choose Oda"):
            self.bind(cart, True)

    def test_selected_oda_without_a_pair_reports_the_missing_connection(self):
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda", "recipe_sources": {"internal": False, "oda": True}})
        for projection in ("summary", "full"):
            result = self.call("recipes", "discover", source="oda", query="middag", projection=projection)
            source = next(row for row in result["result"]["sources"] if row["source"] == "oda")
            self.assertEqual(source["status"], "ineligible")
            self.assertIn("Finish connecting Oda on this host", source["reason"])
            self.assertIn("On a Dot, follow store_readiness.connection_check", source["reason"])

    def test_explicit_no_store_suspends_legacy_pair_until_oda_is_selected_again(self):
        cart = self.cart_receipt()
        # A legacy planning home has never answered the store question.
        self.bind(cart, True)
        receipt, page = self.search()
        self.assertTrue(self.call("recipes", "oda_candidates", receipt=receipt, catalog=page)["ok"])
        choice = self.call("setup", "apply", keep_current=False, changes={"store_choice": "none"})["result"]
        self.assertNotIn("store", [s["id"] for s in choice["current"]["recipe_source_overview"]])
        self.call("setup", "apply", keep_current=True)
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=receipt, catalog=page)["ok"])
        stopped = self.call("recipes", "discover", source="oda", query="middag", projection="summary")["result"]
        self.assertEqual(stopped["sources"][0]["status"], "ineligible")
        with self.assertRaisesRegex(ValueError, "choose Oda"):
            self.bind(cart, True)
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda"})
        self.assertTrue(self.call("recipes", "oda_candidates", receipt=receipt, catalog=page)["ok"])

    def test_discovery_keeps_latest_verified_query_and_reports_its_historical_origin(self):
        self.call("setup", "apply", keep_current=False, changes={"store_choice": "oda"})
        self.call("setup", "apply", keep_current=True)
        self.bind(self.cart_receipt(), True)
        query = "Published recipe outside the default planning queries"
        old_receipt, old_page = self.search(query=query)
        fresh_source = {"name": "New dinner", "source": {"external_id": "109", "url": "https://oda.com/no/recipes/109-new-dinner/"}}
        fresh_receipt, fresh_page = self.search([fresh_source], query=query)
        fresh = self.call("recipes", "oda_candidates", receipt=fresh_receipt, catalog=fresh_page)["result"]
        same = self.call("recipes", "oda_candidates", receipt=fresh_receipt, catalog=fresh_page)["result"]
        self.assertEqual(same["candidates"], fresh["candidates"])
        self.assertFalse(self.call("recipes", "oda_candidates", receipt=old_receipt, catalog=old_page)["ok"])
        for projection in ("full", "summary"):
            result = self.call("recipes", "discover", source="oda", query=query, projection=projection)["result"]
            row = next(s for s in result["sources"] if s["source"] == "oda")
            self.assertEqual(row["catalog_evidence"], {"scope": "historical_hosted_oda_recipe_search",
                             "request_id": fresh_receipt, "observed_at": fresh["original_observed_at"]})
            self.assertEqual(result["recipes"][0]["discovery_ref"], fresh["candidates"][0]["discovery_ref"])
        with patch("retailer_recipes._fetch_retail_webpage", return_value=self.fixture.fetched(fresh_source, ingredients=["200 g ris"])):
            ranked = self.call("menu", "plan", planner_input={"days": [1], "portions": 2})["result"]["plan"]
        oda = next(source for source in ranked["discovery"]["sources"] if source["source"] == "oda")
        self.assertEqual(oda["catalog_evidence"][query]["request_id"], fresh_receipt)
        self.assertEqual(oda["discovered"], 1)
        self.assertEqual(oda["pages"], 1)
        self.assertFalse(ranked["discovery"]["ai_fallback_eligible"])
        with patch.object(dots_oda_recipes, "MAX_PAGES", 2):
            for query in ("suppe", "bønner"):
                receipt, page = self.search(query=query)
                self.assertTrue(self.call("recipes", "oda_candidates", receipt=receipt, catalog=page)["ok"])
            # A late replay cannot reinsert an older version even after query eviction.
            self.assertFalse(self.call("recipes", "oda_candidates", receipt=old_receipt, catalog=old_page)["ok"])
        store = StateStore(self.plan / "state", {"provider": "none", "household": self.plan.name})
        with store.locked() as saved:
            saved[dots_oda_recipes.PAGES]["pages"][-1]["catalog"]["recipes"][0]["title"] = "Changed after restore"
        rejected = self.call("recipes", "discover", source="oda", query="bønner", projection="summary")["result"]
        self.assertEqual(rejected["sources"][0]["status"], "unavailable")

    def test_public_oda_url_numeric_portions_and_foreign_provider_remain_distinct(self):
        self.bind(self.cart_receipt(), True)
        for provider in ("oda", "mathem"):
            source = self.fixture.source(provider)
            url = source["source"]["url"]
            published = self.fixture.response(source, yield_text="4", ingredients=["200 g ris"])
            with patch("recipe_operations.fetch_public_webpage", return_value=published):
                result = self.call("recipes", "import", source_kind="url", url=url, storage_decision={
                    "storage": "full", "basis": "private_use", "evidence": "Source was supplied for this private test."})
            if provider == "oda":
                self.assertTrue(result["ok"], result)
                recipe = result["result"]["recipe"]
                self.assertEqual(recipe["portions"], 4)
                self.assertEqual(recipe["source_provider"], "oda")
                self.assertEqual(recipe["portions_evidence"]["basis"], "source")
            else:
                self.assertFalse(result["ok"])
                self.assertIn("requires MATHEM", result["error"])

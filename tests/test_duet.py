import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import StateStore, initial_state
import duet
import duet_checkpoints as checkpoints
import duet_store
import foreground
from install import write_json
from recipes import RecipeStore
from service import Application


BUILD = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "release_tag": None}


class FirstRunSetup(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.receipts = foreground.receipt_directory(self.home, create=True)

    def application(self):
        return Application(StateStore(self.home, {"household": "Synthetic kitchen", "provider": "none"}), None, None)

    def call(self, operation, action=None, **settings):
        request = {"operation": operation, **({"action": action} if action else {}), **settings}
        response, code = foreground.call(self.receipts, str(uuid.uuid4()), request, {}, self.application, BUILD, duet=True)
        self.assertEqual(code, 0, response)
        return response["result"]

    def choose(self, store):
        return self.call("setup", "apply", keep_current=False, changes={"store_choice": store})

    def test_keeping_preferences_leaves_an_unanswered_store_choice_open(self):
        initial = self.call("setup", "show")
        self.assertIsNone(initial["current"]["store_choice"])
        self.assertIn("connect a grocery store?", initial["question"])
        preferences = self.call("setup", "apply", keep_current=True)
        self.assertTrue(preferences["configured"])
        self.assertEqual(preferences["store_readiness"]["connection"], "not_selected")
        self.assertNotIn("store_choice", preferences["setup"])

        skipped = self.choose("none")
        self.assertTrue(skipped["configured"])
        self.assertEqual(skipped["setup"]["reviewed_at"], preferences["setup"]["reviewed_at"])
        self.assertEqual(skipped["store_readiness"]["connection"], "skipped")
        self.assertEqual(skipped["store_readiness"]["shopping"], "shopping_list")
        self.assertEqual(skipped["store_readiness"]["owner_steps"], {})
        self.assertNotIn("https://", skipped["store_readiness"]["next"])

    def test_custom_preferences_can_finish_before_choosing_a_store(self):
        configured = self.call("setup", "apply", keep_current=False, changes={"people": 3, "portions": 4})
        self.assertTrue(configured["configured"])
        self.assertEqual(configured["store_readiness"]["connection"], "not_selected")
        self.assertEqual((configured["current"]["people"], configured["current"]["portions"]), (3, 4))

    def test_resumed_store_choice_pending_does_not_block_duet_preferences(self):
        legacy = self.application().handle({"operation": "setup", "action": "apply", "keep_current": False,
                                            "changes": {"people": 3, "portions": 4}, "review_store_choice": True})
        self.assertTrue(legacy["setup"]["store_choice_pending"])
        resumed = self.call("setup", "apply", keep_current=True)
        self.assertTrue(resumed["configured"])
        self.assertNotIn("store_choice_pending", resumed["setup"])
        self.assertEqual(resumed["store_readiness"]["connection"], "not_selected")
        self.assertEqual((resumed["current"]["people"], resumed["current"]["portions"]), (3, 4))

    def test_selected_retailer_guides_setup_and_survives_a_store_switch(self):
        oda = self.choose("oda")
        self.assertTrue(oda["configuration_required"])
        self.assertIn("Keep these settings or change them", oda["question"])
        self.assertIn("store_readiness.next", oda["next"])
        selected = oda["store_readiness"]["next"]
        self.assertEqual(selected, oda["guide"]["store_connections_on_duet"]["oda"])
        self.assertIn("https://oda.com/mcp", selected)
        self.assertIn("https://claude.ai/customize/connectors", selected)
        self.assertIn("duet store-result", selected)
        self.assertIn("Return control", selected)
        self.assertNotIn("cart", selected)
        steps = oda["store_readiness"]["owner_steps"]
        self.assertIn("https://claude.ai/customize/connectors", steps["connect_mcp"])
        self.assertIn("Discover", steps["connect_mcp"])
        self.assertIn("opens Plugins, select Connectors and use Search", steps["connect_mcp"])
        self.assertIn("select Connect", steps["connect_mcp"])
        self.assertIn("Return control", steps["browser_sign_in"])

        configured = self.call("setup", "apply", keep_current=False, changes={"people": 3, "portions": 4})
        self.assertEqual(configured["store_readiness"]["selected_store"], "oda")
        for store, fragments in {
            "mathem": ("https://www.mathem.se/mcp", "https://www.mathem.se/se/", "product_search", "Return control"),
            "meny": ("no MCP connector", "https://meny.no/", "Trumf sign-in", "Return control"),
        }.items():
            with self.subTest(store=store):
                switched = self.choose(store)
                self.assertTrue(switched["configured"])
                self.assertEqual((switched["current"]["people"], switched["current"]["portions"]), (3, 4))
                self.assertEqual(switched["setup"]["reviewed_at"], configured["setup"]["reviewed_at"])
                readiness = self.call("setup", "show")["store_readiness"]
                self.assertEqual(self.call("status")["store_readiness"], readiness)
                self.assertEqual(readiness["selected_store"], store)
                self.assertEqual(readiness["connection"], "unverified")
                self.assertEqual("connect_mcp" in readiness["owner_steps"], store == "mathem")
                for fragment in fragments:
                    self.assertIn(fragment, readiness["next"])

    def test_unavailable_connector_gives_setup_steps_and_keeps_the_choice(self):
        self.choose("oda")
        request_id = str(uuid.uuid4())
        request = {"provider": "oda", "operation": "catalog", "action": "products",
                   "transport": "connector", "query": "havregryn", "limit": 3}
        started, code = foreground.duet_store_command(self.receipts, request_id, request, "store", self.application, BUILD)
        self.assertEqual(code, 0)
        unavailable, code = foreground.duet_store_command(
            self.receipts, request_id, reply(started["read"], unavailable=True), "store-result", self.application, BUILD,
        )
        self.assertEqual((unavailable["status"], code), ("store_read_unavailable", 1))
        self.assertIn("public catalog", unavailable["next"])
        self.assertIn("after the connection or task access changes", unavailable["next"])
        self.assertNotIn("Customize", unavailable["next"])
        replay, code = foreground.receipt_view(foreground.read_receipt(self.receipts, request_id), request_id)
        self.assertEqual((replay["status"], replay["next"], code), (unavailable["status"], unavailable["next"], 1))
        self.assertEqual(self.call("setup", "show")["current"]["store_choice"], "oda")


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.household = str(uuid.uuid4())
        self.scratch = self.root / "scratch"
        self.backup = self.root / "offline"
        (self.backup / "state").mkdir(parents=True)
        self.config = {"household": "Synthetic kitchen", "provider": "none"}
        write_json(self.backup / "config.json", self.config)
        write_json(self.backup / "backup.json", {"format": 1, "complete": True})
        write_json(self.backup / "state/state.json", initial_state(self.config))
        RecipeStore(self.backup / "state/recipes.sqlite3", self.config["household"]).search(limit=1)

    def test_oda_purchase_marker_does_not_reach_a_published_checkpoint(self):
        folder = foreground.receipt_directory(self.backup / "state", create=True)
        request_id = str(uuid.uuid4())
        request = {"provider": "oda", "operation": "catalog", "action": "products",
                   "transport": "connector", "query": "oats", "include_previously_bought": True}
        pending, _ = foreground.duet_store_command(folder, request_id, request, "store", None, BUILD)
        page = {"query": "oats", "has_more": False, "products": [
            {"id": 1, "name": "Oats", "unitPrice": "5.00", "previously_bought": True}]}
        observed = reply(pending["read"], {"result": [page]})
        result, _ = foreground.duet_store_command(folder, request_id, observed, "store-result", None, BUILD)
        self.assertIs(result["result"]["products"][0]["previously_bought"], True)
        _, record = self.record()
        with zipfile.ZipFile(self.project / f"backup-{record['archive']}.zip") as archive:
            receipt = archive.read((folder / f"{request_id}.json").relative_to(self.backup).as_posix())
            self.assertNotIn(b"previously", receipt)
            self.assertEqual(json.loads(receipt)["response"]["result"]["products"][0]["display"]["unit_price"], "5.00")

    def record(self, parent=None):
        local_zip = self.root / f"{uuid.uuid4()}.zip"
        archive = checkpoints.create_archive(self.backup, local_zip)
        record = {"format": 1, "household_id": self.household, "parent": parent, "archive": archive, "build": BUILD}
        name = checkpoints.manifest_id(record)
        local_json = self.root / f"{name}.json"
        local_json.write_bytes(checkpoints.encode(record))
        checkpoints.publish_file(self.project, f"backup-{archive}.zip", local_zip, archive)
        checkpoints.publish_file(self.project, f"checkpoint-{name}.json", local_json, name)
        return name, record

    def runner(self, expected=None):
        return duet.Household(SimpleNamespace(project=self.project, scratch=self.scratch, expect=expected))

    def test_sequential_checkpoint_preserves_hidden_receipts_and_rejects_stale_copy(self):
        first, _ = self.record()
        (self.backup / "state/.original-receipt").write_bytes(b"original")
        second, record = self.record(first)
        (self.project / ".partial-abandoned").write_bytes(b"truncated archive")
        self.assertEqual(checkpoints.latest(checkpoints.history(self.project), first), second)
        extracted = self.root / "extracted"
        checkpoints.extract(self.project, record, extracted)
        self.assertEqual((extracted / "state/.original-receipt").read_bytes(), b"original")
        self.assertEqual((extracted / "state/recipes.sqlite3").read_bytes(),
                         (self.backup / "state/recipes.sqlite3").read_bytes())
        (self.project / f"checkpoint-{second}.json").unlink()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "previously confirmed"):
            self.runner(second).head()

    def test_competing_children_survive_and_stop_normal_resume(self):
        first, _ = self.record()
        (self.backup / "state/.choice").write_text("A")
        child_a, info_a = self.record(first)
        (self.backup / "state/.choice").write_text("B")
        child_b, info_b = self.record(first)
        self.assertNotEqual(child_a, child_b)
        with self.assertRaisesRegex(checkpoints.CheckpointError, "one current revision"):
            self.runner().head()
        for branch, info in (("A", info_a), ("B", info_b)):
            destination = self.root / branch
            checkpoints.extract(self.project, info, destination)
            self.assertEqual((destination / "state/.choice").read_text(), branch)

    def test_damaged_head_does_not_fall_back_to_its_parent(self):
        first, _ = self.record()
        (self.backup / "state/.new").write_text("new")
        second, record = self.record(first)
        checkpoints.archive_path(self.project, record).write_bytes(b"torn")
        with self.assertRaisesRegex(checkpoints.CheckpointError, "failed its checksum"):
            self.runner(first).head()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "failed its checksum"):
            checkpoints.extract(self.project, checkpoints.read_manifest(self.project, second), self.root / "broken")
        (self.project / f"checkpoint-{first}.json").unlink()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "ancestor"):
            self.runner().head()

    def test_partial_installer_backup_never_adopts_empty_defaults(self):
        recipe_bank = self.backup / "state/recipes.sqlite3"
        saved = recipe_bank.read_bytes()
        recipe_bank.unlink()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "original household state"):
            checkpoints.validate_backup(self.backup)
        recipe_bank.write_bytes(saved[:150])
        with self.assertRaisesRegex(checkpoints.CheckpointError, "complete SQLite"):
            checkpoints.validate_backup(self.backup)
        recipe_bank.unlink()
        with sqlite3.connect(recipe_bank) as db:
            db.execute("create table unrelated (id integer)")
        with self.assertRaisesRegex(checkpoints.CheckpointError, "complete SQLite"):
            checkpoints.validate_backup(self.backup)
        recipe_bank.write_bytes(saved)
        (self.backup / "state/state.json").unlink()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "original household state"):
            checkpoints.validate_backup(self.backup)

    def test_checksum_does_not_make_unsafe_archive_paths_valid(self):
        bad = self.root / "traversal.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("state/../../outside", b"invalid")
        digest = hashlib.sha256(bad.read_bytes()).hexdigest()
        bad.replace(self.project / f"backup-{digest}.zip")
        destination = self.root / "expanded"
        with self.assertRaisesRegex(checkpoints.CheckpointError, "file layout"):
            checkpoints.extract(self.project, {"archive": digest}, destination)
        self.assertFalse(destination.exists())
        self.assertFalse((self.root / "outside").exists())

    def pending_candidate(self, parent):
        runner = self.runner(parent)
        self.scratch.mkdir(mode=0o700)
        archive = checkpoints.create_archive(self.backup, runner.payload)
        record = {"format": 1, "household_id": self.household, "parent": parent, "archive": archive, "build": BUILD}
        write_json(runner.binding, {"project": str(self.project), "household_id": self.household,
                                   "base": parent, "pending": str(uuid.uuid4()), "candidate": record})
        return runner

    def test_stale_recovery_preserves_both_scratch_and_current_project(self):
        parent, _ = self.record()
        (self.backup / "state/.change").write_text("pending")
        runner = self.pending_candidate(parent)
        (self.backup / "state/.change").write_text("published")
        current, _ = self.record(parent)
        files = set(self.project.iterdir())
        session = runner.session()
        with self.assertRaisesRegex(checkpoints.CheckpointError, "Preserve"):
            runner.execute(SimpleNamespace(action="recover"))
        self.assertEqual(set(self.project.iterdir()), files)
        self.assertEqual(runner.session(), session)
        self.assertTrue(runner.payload.exists())
        self.assertEqual(runner.head()[0], current)

    def test_competing_init_during_upload_does_not_publish_a_second_root(self):
        runner = self.pending_candidate(None)
        publish = checkpoints.publish_file
        (self.backup / "state/.change").write_text("competing")

        def competing_publish(*args):
            publish(*args)
            with patch.object(checkpoints, "publish_file", publish):
                self.record()

        with patch.object(checkpoints, "publish_file", competing_publish):
            with self.assertRaisesRegex(checkpoints.CheckpointError, "Preserve"):
                runner.execute(SimpleNamespace(action="recover"))
        self.assertEqual(len(runner.history()), 1)
        self.assertNotEqual(runner.head()[0], checkpoints.manifest_id(runner.session()["candidate"]))

    def test_recover_published_candidate_when_original_reply_disappeared(self):
        first, _ = self.record()
        runner = self.runner(first)
        self.scratch.mkdir(mode=0o700)
        (self.backup / "state/.new").write_text("new")
        second, record = self.record(first)
        request_id = str(uuid.uuid4())
        write_json(runner.binding, {"project": str(self.project), "household_id": self.household,
                                   "base": first, "pending": request_id, "candidate": record})
        result, code = runner.execute(SimpleNamespace(action="recover"))
        self.assertEqual((code, result["checkpoint"], result["original_request_id"]), (0, second, request_id))
        self.assertIsNone(runner.session()["pending"])
        with patch.object(runner, "runtime", return_value=(None, None, {**BUILD, "release_tag": "v3.2.1"})):
            self.assertEqual(runner.ready()[1], second)

    def test_wrong_store_result_uuid_does_not_publish_a_checkpoint(self):
        first, record = self.record()
        runner = self.runner(first)
        self.scratch.mkdir(mode=0o700)
        session = {"project": str(self.project), "household_id": self.household, "base": first,
                   "pending": None, "candidate": None}
        request_id = str(uuid.uuid4())
        missing, exit_code = foreground.duet_store_command(
            self.root, request_id, {}, "store-result", None, BUILD)
        self.assertEqual(missing["status"], "store_read_not_found")
        self.assertFalse((self.root / f"{request_id}.json").exists())
        with (patch.object(runner, "ready", return_value=(session, first, record)),
              patch.object(runner, "foreground", return_value=(missing, exit_code)),
              patch.object(runner, "finish", side_effect=AssertionError("receipt lookup made no change")),
              patch.object(duet.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}")))):
            result, code = runner.execute(SimpleNamespace(action="store-result", request_id=request_id))
        self.assertEqual((code, result["checkpoint"]), (1, first))
        self.assertIsNone(runner.session()["pending"])


def reply(frame, payload=None, **extra):
    fields = ("read_id", "provider", "transport", "tool", "origin", "arguments_sha256")
    result = {key: frame[key] for key in fields}
    result["observed_at"] = datetime.now(timezone.utc).isoformat()
    if payload is not None:
        result.update(arguments=frame["arguments"], result=payload)
    return result | extra


class StoreReads(unittest.TestCase):
    def test_purchase_marker_is_a_single_oda_connector_response_only(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request_id = str(uuid.uuid4())
        request = {"provider": "oda", "operation": "catalog", "action": "products",
                   "transport": "connector", "query": "oats", "include_previously_bought": True}

        def command(action, data):
            return foreground.duet_store_command(folder, request_id, data, action, None, BUILD)[0]

        for bad in ({"provider": "mathem"}, {"transport": "browser"}, {"action": "recipes"},
                    {"include_previously_bought": "true"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                duet_store.start({**request, **bad})
        frame = command("store", request)["read"]
        self.assertEqual(frame["arguments"], {"queries": ["oats"], "page": 1, "size": 5})
        with self.assertRaisesRegex(ValueError, "different input"):
            command("store", {**request, "include_previously_bought": False})
        item = {"id": 1, "name": "Oats", "previously_bought": True}
        observation = reply(frame, {"result": [{"query": "oats", "has_more": False, "products": [item]}]})
        with self.assertRaisesRegex(ValueError, "structured read"):
            command("store-result", {**observation, "include_previously_bought": True})
        result = command("store-result", observation)
        self.assertIs(result["result"]["products"][0]["previously_bought"], True)
        self.assertNotIn("previously", (folder / f"{request_id}.json").read_text())
        item["previously_bought"] = False
        replay = command("store-result", observation)
        self.assertEqual(replay["status"], "historical_store_read_observed")
        self.assertNotIn("previously", str(replay))
        self.assertNotIn("previously", str(command("store", request)))
        item["price"] = "100.00"
        with self.assertRaisesRegex(ValueError, "different original observation"):
            command("store-result", observation)

    def test_public_browser_result_is_scoped_to_store_query_and_currency(self):
        for provider, origin, currency in (
                ("oda", "https://oda.com/no/products/1-oats/", "NOK"),
                ("mathem", "https://www.mathem.se/se/products/1-oats/", "SEK"),
                ("meny", "https://meny.no/varer/frokost/oats-12345678", "NOK")):
            frame = duet_store.start({"provider": provider, "operation": "catalog", "action": "products",
                                     "transport": "browser", "query": "oats"})
            data = {"query": "oats", "currency": currency, "products": [{"name": "Fixture oats", "url": origin}]}
            observed = duet_store.complete(frame, reply(frame, data))
            self.assertEqual((observed["status"], observed["evidence"]), ("store_read_observed", "duet_host_public_browser"))
            empty = duet_store.complete(frame, reply(frame, {**data, "products": []}))
            self.assertTrue(empty["ok"])
            with self.assertRaisesRegex(ValueError, "product row"):
                duet_store.complete(frame, reply(frame, {**data, "products": [{"name": "Fixture", "url": origin + "?session=foo"}]}))
            with self.assertRaisesRegex(ValueError, "actual structured"):
                duet_store.complete(frame, reply(frame, data, arguments={"query": "different"}))
            unavailable = duet_store.complete(frame, reply(frame, unavailable=True))
            self.assertEqual(unavailable["status"], "store_read_unavailable")

    def cart(self, provider):
        return {"provider": provider, "operation": "cart", "action": "get", "transport": "connector",
                "selected_address_id": 83}

    def cart_reply(self, frame):
        payload = {"groups": [], "product_quantity_count": 0, "total_gross_amount": "0.00",
                   "total_breakdown": dict.fromkeys(("subtotal", "product_discounts", "coupon_discount", "surcharge",
                                                    "bottle_deposit", "packaging", "delivery_fee", "total"), "0.00"),
                   "delivery_address": {"address": "synthetic street"},
                   "delivery_slot": {"id": 1, "name": "Fixture slot"},
                   "is_unattended_delivery": False,
                   "url": duet_store.STORES[frame["provider"]]["cart"]}
        account = {"result": [{"id": 83, "is_selected": True}, {"id": 19, "is_selected": False}]}
        return reply(frame, payload, account_before=account, account_after=account)

    def test_purchase_fields_are_not_valid_address_evidence(self):
        frame = duet_store.start(self.cart("oda"))
        observation = self.cart_reply(frame)
        observation["account_before"]["result"][0]["previously_bought"] = True
        with self.assertRaises(ValueError):
            duet_store.complete(frame, observation)

    def test_full_oda_cart_or_mathem_cart_never_retains_delivery_address(self):
        for provider in ("oda", "mathem"):
            frame = duet_store.start(self.cart(provider))
            observation = self.cart_reply(frame)
            observation["result"].update(order_id="synthetic wrong record", status="paid", changed=True,
                                         reconciled=True, reason={"unexpected": "synthetic"},
                                         cart={"total": 9900, "delivery_address": "synthetic street"})
            result = duet_store.complete(frame, observation)
            self.assertEqual(result["status"], "store_read_observed")
            self.assertEqual(result["result"]["total"], 0)
            self.assertNotIn("synthetic", json.dumps(result))
            self.assertFalse({"changed", "status", "reconciled"} & result["result"].keys())
            changed = {"result": [{"id": 83, "isSelected": True}, {"id": 20, "isSelected": False}]}
            with self.assertRaisesRegex(ValueError, "observed account"):
                duet_store.complete(frame, {**observation, "account_after": changed})
            observation["result"]["currency"] = "EUR"
            with self.assertRaises((ValueError, RuntimeError)):
                duet_store.complete(frame, observation)

    def test_store_frame_reopen_completed_receipt_and_failed_evidence_are_distinct(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request_id = str(uuid.uuid4())
        app = Mock(side_effect=AssertionError("connector read needs no application"))
        begin = foreground.duet_store_command
        self.assertEqual(foreground.receipt_view(None, request_id)[0]["status"], "not_found")
        prepared, code = begin(directory, request_id, self.cart("oda"), "store", app, BUILD)
        self.assertEqual(code, 0)
        awaiting, code = begin(directory, request_id, self.cart("oda"), "store", app, BUILD)
        self.assertEqual((awaiting["status"], awaiting["read"], code), ("store_read_pending", prepared["read"], 1))
        observation = self.cart_reply(awaiting["read"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            begin(directory, request_id, {**observation, "provider": "mathem"}, "store-result", app, BUILD)
        completed, code = begin(directory, request_id, observation, "store-result", app, BUILD)
        self.assertEqual((completed["status"], code), ("store_read_observed", 0))
        historical, code = begin(directory, request_id, observation, "store-result", app, BUILD)
        self.assertEqual((historical["status"], code), ("historical_store_read_observed", 0))
        self.assertNotIn("duet_read", foreground.read_receipt(directory, request_id))
        self.assertNotIn("account_before", (directory / f"{request_id}.json").read_text())
        with self.assertRaisesRegex(ValueError, "different original observation"):
            begin(directory, request_id, {**observation, "result": {}}, "store-result", app, BUILD)

    def test_stale_frame_and_checkout_boundary(self):
        frame = duet_store.start(self.cart("oda"))
        expired = {**frame, "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()}
        with self.assertRaisesRegex(ValueError, "expired"):
            duet_store.complete(expired, self.cart_reply(frame))
        with self.assertRaises(ValueError):
            duet_store.start({**self.cart("oda"), "action": "change"})
        handoff = {"operation": "handoff", "action": "checkout", "provider": "meny",
                   "date": "2026-12-15", "payment": "vipps", "maximum_total_minor": 15000}
        result = duet_store.handoff(handoff, None)
        self.assertEqual((result["status"], result["outcome"], result["dispatch"]), ("owner_handoff", "unverified", False))
        with self.assertRaisesRegex(ValueError, "payment method"):
            duet_store.handoff({**handoff, "payment": "card"}, None)
        for operation, action in (("recipe_delivery", "begin"), ("recipe_delivery", "ack"),
                                  ("schedule", "due"), ("checkout", "confirm")):
            with self.assertRaises(ValueError):
                foreground.validate_duet_request({"operation": operation, "action": action})

    def test_replayed_handoffs_do_not_repeat_instructions_to_act(self):
        for action in ("cancel_order", "edit_order", "delivery", "checkout"):
            with self.subTest(action=action):
                scope = {"action": action, "provider": "mathem"}
                response = {"status": "owner_handoff", "scope": scope, "dispatch": False,
                            "outcome": "unverified", "next": "Complete the approved step"}
                record = {"response": response, "exit_code": 0, "build": BUILD}
                receipt, _ = foreground.receipt_view(record, str(uuid.uuid4()))
                self.assertEqual(receipt["scope"], scope)
                self.assertFalse(receipt["dispatch"])
                self.assertIn("Reconcile", receipt["next"])
                self.assertEqual(response["next"], "Complete the approved step")

    def test_vipps_handoff_guides_the_agent_to_start_and_the_owner_to_approve(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for provider in ("oda", "meny"):
            with self.subTest(provider=provider):
                request_id = str(uuid.uuid4())
                request = {"provider": provider, "operation": "handoff", "action": "checkout",
                           "date": "2026-12-15", "payment": "vipps", "maximum_total_minor": 15000}
                handoff, code = foreground.duet_store_command(directory, request_id, request, "store", Mock(), BUILD)
                self.assertEqual((handoff["status"], handoff["dispatch"], code), ("owner_handoff", False, 0))
                self.assertIn("records checkout scope", handoff["next"])
                self.assertIn("agent-started Vipps", handoff["next"])
                self.assertIn("owner approves on their phone", handoff["next"])
                second_id = str(uuid.uuid4())
                second, code = foreground.duet_store_command(directory, second_id, request, "store", Mock(), BUILD)
                self.assertEqual((second["dispatch"], second["outcome"], code), (False, "unverified", 0))
                self.assertEqual(second["next"], handoff["next"])
                receipt, code = foreground.receipt_view(foreground.read_receipt(directory, request_id), request_id)
                self.assertEqual((receipt["status"], receipt["dispatch"], code),
                                 ("historical_owner_handoff", False, 0))
                self.assertEqual(receipt["scope"], handoff["scope"])
                self.assertIn("Reconcile any pending or unclear outcome", receipt["next"])
                self.assertNotIn("agent-started Vipps", receipt["next"])


if __name__ == "__main__":
    unittest.main()

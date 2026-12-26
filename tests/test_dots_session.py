"""Real foreground core commands and synthetic native-host recovery."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import termios
import tempfile
import unittest
import uuid
from zoneinfo import ZoneInfo

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
PRODUCT = "/varer/frokost/havregryn-1234567890123"
EDIT_PRODUCT = "/varer/middag/pasta-1234567890222"


class DotsSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mc-dots-session-")
        self.addCleanup(self.temp.cleanup)
        temp_root = Path(self.temp.name).resolve()
        self.root = temp_root / "core"
        self.home = temp_root / "home"
        self.home.mkdir(mode=0o700)
        self.binding = {"origin": "https://meny.no", "browser_id": "synthetic-cloud-browser",
                        "tab_id": "synthetic-owned-tab", "account_sha256": "a" * 64,
                        "cart_context_sha256": "b" * 64}
        self.config = {"household": "Synthetic native household", "browser_binding": self.binding,
                       "allow_cart_writes": True}
        self.quantity = 0
        self.writes = 0
        self.frames = []
        code, result = self.run_session("init", self.config)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["result"]["setup"]["configuration_required"])
        self.assertEqual(self.frames, [])  # Initialization never contacts a provider.
        code, result = self.call({"operation": "setup", "action": "apply", "keep_current": True})
        self.assertEqual(code, 0, result)

    def snapshot(self):
        items = ([{"product_id": PRODUCT, "name": "Synthetic oats", "quantity": self.quantity,
                   "price": 20.0}] if self.quantity else [])
        return {"authenticated": True, "ready": True, "root_count": 1, "items": items,
                "item_root_count": len(items), "control_count": len(items), "empty": not items,
                "total_count": int(bool(items)), "subtotal_count": int(bool(items)),
                "subtotal": self.quantity * 20.0 if items else None, "count": self.quantity,
                "total": self.quantity * 20.0, "delivery_count": 0, "delivery": None}

    def state(self):
        return json.loads((self.root / "state/state.json").read_bytes())

    def files(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def host(self, frame, *, product_window_minimum=110):
        self.assertEqual(frame["browser_binding"], self.binding)
        operation = frame["operation"]
        lifetime = (datetime.fromisoformat(frame["expires_at"])
                    - datetime.fromisoformat(frame.get("click_not_before", frame["emitted_at"]))).total_seconds()
        self.assertGreater(lifetime, 0)
        if operation == "product_search":
            self.assertGreater(lifetime, product_window_minimum)
            self.assertLessEqual(lifetime, 120)
        elif operation == "get_cart" and lifetime > 60:
            intent = self.root / "calls" / frame["command_id"] / "intent.json"
            request = json.loads(intent.read_bytes())["input"]["request"]
            self.assertEqual(request["operation"], "checkout")
            self.assertIn(request["action"], {"prepare_native", "submit_native"})
            self.assertLessEqual(lifetime, 120)
        else:
            self.assertLessEqual(lifetime, 60)
        if operation == "verify_new_cart":
            result = {"authenticated": True, "new_cart": True}
        elif operation == "get_cart":
            result = self.snapshot()
        elif operation == "product_search":
            result = {"query": frame["arguments"]["queries"][0], "page": 1,
                      "requested_size": 5, "semantics": "bounded_relevance_ranked",
                      "authenticated": True, "ready": True, "heading_count": 1,
                      "products": [{"product_id": PRODUCT, "name": "Havregryn",
                                    "package": "100g", "price": "20,00 kr",
                                    "detail_price": "20,00 kroner.", "deposit_status": "none",
                                    "available": True}]}
        elif operation == "manipulate_cart":
            pending = self.state()["pending_cart_change"]  # Must precede stdout issuance.
            self.assertEqual(pending["before"], frame["before_quantities"])
            self.assertEqual(pending["expected"], frame["expected_quantities"])
            self.assertEqual(pending["operations"], frame["arguments"]["operations"])
            self.assertEqual(frame["effect"], "cart_write")
            for item in frame["arguments"]["operations"]:
                self.assertEqual(item["productId"], PRODUCT)
                self.quantity += item["quantity"]
            self.writes += 1
            result = {"dispatched": True}
        else:
            self.fail(f"unexpected provider effect {operation}")
        return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

    def run_session(self, action, value, host=None, environment=None, launch_code=None):
        launch = (["-c", launch_code] if launch_code is not None
                  else [str(SOURCE / "clients/dots_session.py")])
        child = subprocess.Popen([sys.executable, "-I", "-B", *launch,
                                 action, "--root", str(self.root)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env={**os.environ, "HOME": str(self.home), **(environment or {})})
        try:
            self.assertTrue(select.select([child.stdout], [], [], 45)[0], "core readiness timeout")
            self.assertEqual(json.loads(child.stdout.readline()), {"kind": "core_ready", "input_max_bytes": 65536})
            child.stdin.write(json.dumps(value).encode() + b"\n")
            child.stdin.flush()
            while True:
                self.assertTrue(select.select([child.stdout], [], [], 45)[0], "core stdout timeout")
                line = child.stdout.readline()
                self.assertTrue(line, "core exited without a terminal result")
                frame = json.loads(line)
                if frame["kind"] == "core_result":
                    result = frame
                    break
                self.assertEqual(frame["kind"], "native_host_request")
                self.frames.append(frame)
                reply = (host or self.host)(frame)
                if reply is None:
                    if not child.stdin.closed:
                        child.stdin.close()  # Lost host reply, not a definite pre-click stop.
                elif not child.stdin.closed:
                    child.stdin.write(json.dumps(reply).encode() + b"\n")
                    child.stdin.flush()
            child.wait(timeout=10)
            self.assertEqual(child.stderr.read(), b"")
            return child.returncode, result
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
            for stream in (child.stdin, child.stdout, child.stderr):
                if not stream.closed:
                    stream.close()

    def call(self, request, command_id=None, host=None):
        return self.run_session("call", {"request_id": command_id or str(uuid.uuid4()), "request": request}, host)

    def old_checkout_runner(self, action, value, host=None):
        launch = f"""
import runpy
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_meny_checkout
dots_meny_checkout.PENDING = {{"checkout_pending"}}
runpy.run_path({str(SOURCE / 'clients/dots_session.py')!r}, run_name="__main__")
"""
        return self.run_session(action, value, host, launch_code=launch)

    def inspect_cart(self):
        before = self.files()
        result = subprocess.run([sys.executable, "-I", "-B", str(SOURCE / "clients/dots_session.py"),
                                 "inspect-cart", "--root", str(self.root)],
                                check=True, capture_output=True)
        self.assertEqual(self.files(), before)
        return json.loads(result.stdout)["result"]

    def ensure(self, quantity=1):
        return {"operation": "cart", "action": "ensure",
                "requirements": [{"product_id": PRODUCT, "product_name": "Synthetic oats", "quantity": quantity}]}

    def managed_request(self, host=None):
        recipe = {"name": "Synthetic oats", "portions": 2,
                  "ingredients": [{"raw": "100 g havregryn", "item": "havregryn", "quantity": 100,
                                   "unit": "g", "scalable": True}], "steps": ["Cook the oats."],
                  "source": {"kind": "user", "publisher": "Synthetic kitchen", "relationship": "user_supplied"},
                  "rights": {"storage": "full", "credit": "Synthetic test"}}
        code, saved = self.call({"operation": "recipes", "action": "save", "recipe": recipe,
                                 "idempotency_key": "synthetic-managed-oats"})
        self.assertEqual(code, 0, saved)
        ref = saved["result"]["recipe"]
        code, saved = self.call({"operation": "menu", "action": "save", "menu": {
            "week": "2026-W41", "dishes": [{"recipe_ref": {"id": ref["id"], "revision": ref["revision"]},
                                             "portions": 6}],
            "schedule": [{"day": "2026-10-06", "meal": recipe["name"], "portions": 6}]}})
        self.assertEqual(code, 0, saved)
        menu = self.state()["menu"]
        menu_ref = {key: menu[key] for key in ("menu_id", "revision", "digest")}
        request = {"operation": "products", "action": "prepare", "menu_ref": menu_ref}
        code, first = self.call(request, host=host)
        self.assertEqual(code, 0, first)
        requirement = first["result"]["product_plan"]["requirements"][0]["requirement_id"]
        request["candidate_approvals"] = [{"requirement_id": requirement, "candidate_refs": [PRODUCT]}]
        code, prepared = self.call(request, host=host)
        self.assertEqual(code, 0, prepared)
        self.assertEqual(prepared["result"]["product_plan"]["status"], "prepared", prepared)
        self.assertEqual(self.writes, 0)
        code, saved_plan = self.call({"operation": "products", "action": "get",
                                     "product_plan_ref": prepared["result"]["product_plan_ref"]})
        self.assertEqual(code, 0, saved_plan)
        self.prepared_ref = prepared["result"]["product_plan_ref"]
        return {"operation": "products", **prepared["result"]["apply_arguments"], "cart_change_requested": True}

    def personalized_host(self, frame):
        reply = self.host(frame)
        if frame["operation"] == "product_search":
            reply["result"].update(semantics="bounded_personalized", sort_label="Anbefalt for deg")
        return reply

    def timed_managed_apply(self, enclosing_limit=None, request=None):
        request = request or self.managed_request()
        # Only this child gets a controlled monotonic clock. The real CLI,
        # correlated stdin/stdout replies, planner and pending journal still run.
        launch_code = f"""
import sys, time
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session as client
original_monotonic = time.monotonic
elapsed = 0
time.monotonic = lambda: original_monotonic() + elapsed
frames = {{}}
cart_reads = 0
original_emit = client.emit
def emit(value):
    global cart_reads
    if value['kind'] == 'native_host_request':
        operation = value['operation']
        if operation == 'get_cart':
            cart_reads += 1
        cost = (100 if operation == 'product_search' else
                40 if operation == 'verify_new_cart' else
                55 if operation == 'get_cart' and cart_reads <= 3 else 1)
        frames[value['call_id']] = cost
    original_emit(value if value['kind'] == 'core_ready'
                  else {{**value, 'test_elapsed_seconds': elapsed}})
client.emit = emit
original_line = client.Input.line
def line(self, deadline):
    global elapsed
    value = original_line(self, deadline)
    elapsed += frames.pop(value.get('reply_to'), 0)
    if time.monotonic() >= deadline:
        raise client.HouseholdError('controlled host reply deadline reached')
    return value
client.Input.line = line
if {enclosing_limit!r} == 'application_default':
    original_application = client.Application
    def application(*args, **kwargs):
        kwargs.pop('products_apply_budget_seconds')
        return original_application(*args, **kwargs)
    client.Application = application
elif {enclosing_limit!r} == 'native_240':
    original_application = client.application
    def application(root, config, reader, command_id, deadline, **kwargs):
        return original_application(root, config, reader, command_id,
                                    min(deadline, time.monotonic() + 240), **kwargs)
    client.application = application
raise SystemExit(client.main())
"""
        self.frames = []
        return self.run_session("call", {"request_id": str(uuid.uuid4()), "request": request},
                                launch_code=launch_code)

    def test_native_apply_finishes_after_240_seconds_with_bounded_frames(self):
        code, result = self.timed_managed_apply()
        self.assertEqual(code, 0, result)
        self.assertTrue(result["result"]["applied"], result)
        writes = [frame for frame in self.frames if frame["effect"] == "cart_write"]
        self.assertGreater(writes[0]["test_elapsed_seconds"], 240)
        self.assertLess(result["test_elapsed_seconds"], 600)
        self.assertEqual((self.quantity, self.writes), (3, 2))
        state = self.state()
        self.assertEqual(state["cart_plan"]["added_quantities"], {PRODUCT: 3})
        self.assertNotIn("pending_cart_change", state)

    def test_default_application_budget_defers_slow_meny_write_to_a_full_budget(self):
        code, result = self.timed_managed_apply("application_default")
        self.assertEqual(code, 0, result)
        first = result["result"]
        # Reads left less than the MENY cart-write reserve: no write is started.
        self.assertFalse(first["applied"])
        self.assertEqual(first["status"], "validating", first)
        self.assertEqual(first["validation_progress"]["pending_cart_write"], 1)
        self.assertFalse(any(frame["effect"] == "cart_write" for frame in self.frames))
        self.assertEqual((self.quantity, self.writes), (0, 0))
        self.assertNotIn("pending_cart_change", self.state())
        # The continuation reuses the completed reads and writes with a full budget.
        code, result = self.timed_managed_apply(
            "application_default", request={"operation": "products", **first["continue_arguments"]})
        self.assertEqual(code, 0, result)
        self.assertTrue(result["result"]["applied"], result)
        self.assertNotIn("product_search", [frame["operation"] for frame in self.frames])
        self.assertEqual((self.quantity, self.writes), (3, 2))
        self.assertNotIn("pending_cart_change", self.state())

    def test_earlier_native_deadline_stops_slow_apply_before_write(self):
        code, result = self.timed_managed_apply("native_240")
        self.assertEqual(code, 0, result)
        self.assertFalse(result["result"]["applied"])
        self.assertEqual(result["result"]["status"], "rejected_before_write")
        self.assertFalse(result["result"]["cart_write_pending"])
        self.assertEqual(result["result"]["reason"], "cart_read_failed_before_first_batch")
        self.assertFalse(any(frame["effect"] == "cart_write" for frame in self.frames))
        self.assertGreater(result["test_elapsed_seconds"], 240)
        self.assertEqual((self.quantity, self.writes), (0, 0))
        self.assertNotIn("pending_cart_change", self.state())

    def test_personalized_search_preserves_scope_through_saved_plan_and_apply(self):
        request = self.managed_request(host=self.personalized_host)
        code, saved = self.call({"operation": "products", "action": "get",
                                 "product_plan_ref": self.prepared_ref})
        self.assertEqual(code, 0, saved)
        plan = saved["result"]
        self.assertEqual(plan["scope"]["search_semantics"], "bounded_personalized")
        scope = plan["requirements"][0]["search_scope"]
        self.assertEqual((scope["semantics"], scope["sort_label"], scope["requested_size"]),
                         ("bounded_personalized", "Anbefalt for deg", 5))
        code, applied = self.call(request, host=self.personalized_host)
        self.assertEqual(code, 0, applied)
        self.assertTrue(applied["result"]["applied"], applied)
        self.assertEqual((self.quantity, self.writes), (3, 2))

    def test_personalized_search_mode_drift_requires_review_without_writes(self):
        request = self.managed_request(host=self.personalized_host)
        code, result = self.call(request)  # Same product, now relevance-ranked.
        self.assertEqual(code, 0, result)
        self.assertFalse(result["result"]["applied"])
        self.assertEqual((self.quantity, self.writes), (0, 0))
        self.assertNotIn("pending_cart_change", self.state())

    def test_mixed_search_modes_are_reported_from_actual_observations(self):
        recipe = {"name": "Synthetic oats with milk", "portions": 2,
                  "ingredients": [{"raw": "100 g havregryn", "item": "havregryn", "quantity": 100,
                                   "unit": "g", "scalable": True},
                                  {"raw": "200 ml melk", "item": "melk", "quantity": 200,
                                   "unit": "ml", "scalable": True}], "steps": ["Cook the oats."],
                  "source": {"kind": "user", "publisher": "Synthetic kitchen", "relationship": "user_supplied"},
                  "rights": {"storage": "full", "credit": "Synthetic test"}}
        code, saved = self.call({"operation": "recipes", "action": "save", "recipe": recipe,
                                 "idempotency_key": "synthetic-mixed-search"})
        self.assertEqual(code, 0, saved)
        ref = saved["result"]["recipe"]
        code, saved = self.call({"operation": "menu", "action": "save", "menu": {
            "week": "2026-W41", "dishes": [{"recipe_ref": {"id": ref["id"], "revision": ref["revision"]},
                                             "portions": 6}],
            "schedule": [{"day": "2026-10-06", "meal": recipe["name"], "portions": 6}]}})
        self.assertEqual(code, 0, saved)
        menu = self.state()["menu"]
        reads = []
        def mixed(frame):
            if frame["operation"] == "product_search":
                reads.append(frame)
                if len(reads) == 1:
                    return self.personalized_host(frame)
            return self.host(frame)
        code, result = self.call({"operation": "products", "action": "prepare",
                                  "menu_ref": {key: menu[key] for key in ("menu_id", "revision", "digest")}}, host=mixed)
        self.assertEqual(code, 0, result)
        plan = result["result"]["product_plan"]
        self.assertEqual(len(reads), 2)
        self.assertEqual(plan["scope"]["search_semantics"], "mixed_bounded")
        self.assertEqual({row["observation"]["scope"]["semantics"] for row in plan["requirements"]},
                         {"bounded_personalized", "bounded_relevance_ranked"})
        self.assertEqual(self.writes, 0)

    def clear_request(self):
        code, cart = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, cart)
        return {"operation": "cart", "action": "clear", "cart_digest": cart["result"]["cart_digest"]}

    def two_product_request(self, cache=None):
        milk = "/varer/meieri/melk-1234567890124"
        quantities, searches = {}, []
        cache = cache if cache is not None else {}
        def host(frame):
            operation = frame["operation"]
            if operation in {"verify_new_cart", "product_search"}:
                reply = self.host(frame)
                if operation == "product_search":
                    if cache.get("cached") is not None:
                        work = self.state()["menu_planning"]["prepared"][cache["validation_ref"]]["validation_work"]
                        self.assertEqual(next(iter(work["searches"].values()))["observed_at"], cache["cached"]["observed_at"])
                    query = frame["arguments"]["queries"][0]
                    searches.append(query)
                    if "melk" in query.casefold():
                        reply["result"]["products"] = [{"product_id": milk, "name": "Melk",
                            "package": "200ml", "price": "10,00 kr", "detail_price": "10,00 kroner.",
                            "deposit_status": "none", "available": True}]
                return reply
            self.assertEqual(frame["browser_binding"], self.binding)
            self.assertLessEqual((datetime.fromisoformat(frame["expires_at"])
                                - datetime.fromisoformat(frame["emitted_at"])).total_seconds(), 60)
            if operation == "get_cart":
                result = self.snapshot()
                items = [{"product_id": product, "name": "Melk" if product == milk else "Havregryn",
                          "quantity": quantity, "price": quantity * (10 if product == milk else 20)}
                         for product, quantity in quantities.items()]
                result.update(items=items, item_root_count=len(items), control_count=len(items), empty=not items,
                              total_count=int(bool(items)), subtotal_count=int(bool(items)),
                              subtotal=sum(item["price"] for item in items) if items else None,
                              total=sum(item["price"] for item in items), count=sum(quantities.values()))
            else:
                self.assertEqual(operation, "manipulate_cart")
                pending = self.state()["pending_cart_change"]
                self.assertEqual(frame["before_quantities"], quantities)
                self.assertEqual(pending["before"], quantities)
                self.assertEqual(pending["operations"], frame["arguments"]["operations"])
                for item in frame["arguments"]["operations"]:
                    self.assertIn(item["productId"], (PRODUCT, milk))
                    self.assertEqual(item["quantity"], 1)
                    quantities[item["productId"]] = quantities.get(item["productId"], 0) + 1
                self.assertEqual(frame["expected_quantities"], quantities)
                self.writes += 1
                result = {"dispatched": True}
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}
        recipe = {"name": "Synthetic oats and milk", "portions": 2,
                  "ingredients": [{"raw": "100 g havregryn", "item": "havregryn", "quantity": 100,
                                   "unit": "g", "scalable": True},
                                  {"raw": "200 ml melk", "item": "melk", "quantity": 200,
                                   "unit": "ml", "scalable": True}], "steps": ["Cook the oats."],
                  "source": {"kind": "user", "publisher": "Synthetic kitchen", "relationship": "user_supplied"},
                  "rights": {"storage": "full", "credit": "Synthetic test"}}
        code, saved = self.call({"operation": "recipes", "action": "save", "recipe": recipe,
                                 "idempotency_key": "synthetic-two-product-apply"})
        self.assertEqual(code, 0, saved)
        ref = saved["result"]["recipe"]
        code, saved = self.call({"operation": "menu", "action": "save", "menu": {
            "week": "2026-W41", "dishes": [{"recipe_ref": {"id": ref["id"], "revision": ref["revision"]},
                                             "portions": 2}],
            "schedule": [{"day": "2026-10-06", "meal": recipe["name"], "portions": 2}]}})
        self.assertEqual(code, 0, saved)
        menu = self.state()["menu"]
        request = {"operation": "products", "action": "prepare",
                   "menu_ref": {key: menu[key] for key in ("menu_id", "revision", "digest")}}
        code, first = self.call(request, host=host)
        self.assertEqual(code, 0, first)
        request["candidate_approvals"] = [{"requirement_id": row["requirement_id"],
            "candidate_refs": [row["observation"]["products"][0]["product_ref"]]}
            for row in first["result"]["product_plan"]["requirements"]]
        code, ready = self.call(request, host=host)
        self.assertEqual(code, 0, ready)
        self.assertEqual(ready["result"]["product_plan"]["status"], "prepared", ready)
        apply = {"operation": "products", **ready["result"]["apply_arguments"], "cart_change_requested": True}
        return apply, host, quantities, searches, milk

    def test_two_product_apply_continues_one_search_with_cached_time_and_expiry(self):
        cache = {}
        apply, host, quantities, searches, milk = self.two_product_request(cache)
        searches.clear()
        command_id = str(uuid.uuid4())
        code, partial = self.call(apply, command_id, host)
        self.assertEqual(code, 0, partial)
        self.assertEqual(partial["result"]["status"], "validating")
        self.assertFalse(partial["result"]["applied"])
        self.assertFalse(partial["result"]["cart_changed"])
        self.assertEqual(len(searches), 1)
        self.assertEqual((quantities, self.writes), ({}, 0))
        self.assertIsNone(self.state().get("pending_cart_change"))
        validation_ref = partial["result"]["product_plan_ref"]
        cache["validation_ref"] = validation_ref
        work = self.state()["menu_planning"]["prepared"][validation_ref]["validation_work"]
        cached = next(iter(work["searches"].values()))
        cache["cached"] = cached
        self.assertEqual(len(work["searches"]), 1)
        frames = len(self.frames)
        self.assertEqual(self.call(apply, command_id, host), (0, partial))
        self.assertEqual(len(self.frames), frames)
        code, applied = self.call({"operation": "products", **partial["result"]["continue_arguments"]}, host=host)
        self.assertEqual(code, 0, applied)
        self.assertTrue(applied["result"]["applied"], applied)
        self.assertEqual(len(searches), 2)
        self.assertNotEqual(searches[0], searches[1])
        cache["cached"] = None
        self.assertEqual(quantities, {PRODUCT: 1, milk: 1})
        self.assertEqual(self.state()["cart_plan"]["added_quantities"], quantities)
        self.assertIsNone(self.state().get("pending_cart_change"))
        # A failed first reply consumes the allowance too; no second search is emitted.
        def failed(frame):
            reply = host(frame)
            if frame["operation"] == "product_search":
                reply.pop("result")
                reply["error"] = "synthetic read failed"
            return reply
        frame_count = len(self.frames)
        code, fresh = self.call(apply, host=failed)
        self.assertEqual(code, 0, fresh)
        self.assertEqual(fresh["result"]["status"], "validating")
        self.assertEqual(fresh["result"]["validation_progress"]["pending_search_count"], 2)
        self.assertEqual(sum(f["operation"] == "product_search" for f in self.frames[frame_count:]), 1)
        code, fresh = self.call({"operation": "products", **fresh["result"]["continue_arguments"]}, host=host)
        self.assertEqual(code, 0, fresh)
        self.assertEqual(fresh["result"]["status"], "validating")
        # An expired saved cycle cannot dispatch its cached facts.
        state = self.state()
        work = state["menu_planning"]["prepared"][fresh["result"]["product_plan_ref"]]["validation_work"]
        work["started_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(state))
        writes, reads = self.writes, len(searches)
        code, restarted = self.call({"operation": "products", **fresh["result"]["continue_arguments"]}, host=host)
        self.assertEqual(code, 0, restarted)
        self.assertEqual(restarted["result"]["status"], "validating")
        self.assertTrue(restarted["result"]["validation_progress"]["restarted"])
        self.assertEqual(len(searches), reads + 1)
        self.assertEqual(self.writes, writes)
        self.assertIsNone(self.state().get("pending_cart_change"))

    def restore_partial_two_product_cart(self, lose_reply=False):
        apply, host, quantities, searches, milk = self.two_product_request()
        def finish(request, operator=host):
            for _ in range(3):
                code, result = self.call(request, host=operator)
                if result.get("result", {}).get("status") != "validating":
                    return code, result
                args = result["result"]["continue_arguments"]
                if request.get("restore_missing"):
                    # Recover a lost validating reply through the real get path.
                    code, fetched = self.call({"operation": "products", "action": "get",
                                              "product_plan_ref": result["result"]["product_plan_ref"]})
                    self.assertEqual(code, 0, fetched)
                    self.assertEqual(fetched["result"]["continue_arguments"], args)
                    args = fetched["result"]["continue_arguments"]
                    self.assertTrue(args["restore_missing"])
                    self.assertEqual(args["cart_digest"], request["cart_digest"])
                request = {"operation": "products", **args}
            self.fail("two-product validation failed to finish")
        def partial(frame):
            if frame["operation"] == "manipulate_cart":
                self.assertEqual(frame["expected_quantities"], {PRODUCT: 1, milk: 1})
                # The host finishes both clicks. An independent cart edit then
                # removes one product before the verification read.
                reply = host(frame)
                quantities.pop(PRODUCT)
                return reply
            return host(frame)
        code, first = finish(apply, partial)
        self.assertEqual(code, 0, first)
        self.assertFalse(first["result"]["applied"])
        self.assertIsNotNone(self.state().get("pending_cart_change"))
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"}, host=host)
        self.assertEqual(code, 0, recovered)
        state = self.state()
        self.assertEqual(state["cart_plan"]["baseline_quantities"], {milk: 1})
        self.assertEqual(state["cart_plan"]["added_quantities"], {})
        digest = state["cart_plan"]["pending_cart_digest"]
        code, decision = self.call({"operation": "cart", "action": "reconcile", "decision": "keep_current",
                                   "menu_ref": state["cart_plan"]["menu_ref"], "cart_digest": digest}, host=host)
        self.assertEqual(code, 0, decision)
        code, ordinary = finish(apply)
        self.assertEqual(code, 0, ordinary)
        self.assertTrue(ordinary["result"]["applied"])
        self.assertEqual((quantities, self.writes), ({milk: 1}, 1))
        restoration = {**apply, "restore_missing": True, "cart_digest": digest}
        code, stale = finish({**restoration, "cart_digest": "0" * 64})
        self.assertEqual(code, 1, stale)
        self.assertEqual((quantities, self.writes), ({milk: 1}, 1))
        def changed(frame):
            reply = host(frame)
            if frame["operation"] == "product_search":
                reply["result"]["products"][0].update(price="999,00 kr", detail_price="999,00 kroner.")
            return reply
        code, drift = finish(restoration, changed)
        self.assertEqual(code, 0, drift)
        self.assertFalse(drift["result"]["applied"])
        self.assertEqual((quantities, self.writes), ({milk: 1}, 1))
        writes = []
        def restore_host(frame):
            if frame["operation"] == "manipulate_cart":
                writes.append(frame)
                self.assertEqual(frame["arguments"]["operations"], [{"productId": PRODUCT, "quantity": 1}])
                self.assertEqual(frame["before_quantities"], {milk: 1})
            reply = host(frame)
            return None if lose_reply and frame["operation"] == "manipulate_cart" else reply
        code, restored = finish(restoration, restore_host)
        self.assertEqual(code, 0, restored)
        self.assertEqual(len(writes), 1)
        self.assertEqual((quantities, self.writes), ({milk: 1, PRODUCT: 1}, 2))
        if lose_reply:
            self.assertFalse(restored["result"]["applied"])
            self.assertIsNotNone(self.state().get("pending_cart_change"))
            code, recovered = self.call({"operation": "cart", "action": "reconcile_change"}, host=host)
            self.assertEqual(code, 1, recovered)
            self.assertIn("pending_cart_change", self.state())
            self.assertEqual(self.writes, 2)
            return
        else:
            self.assertTrue(restored["result"]["applied"])
        self.assertIsNone(self.state().get("pending_cart_change"))
        self.assertEqual(self.state()["cart_plan"]["baseline_quantities"], {milk: 1})
        self.assertEqual(self.state()["cart_plan"]["added_quantities"], {PRODUCT: 1})

    def test_explicit_restore_missing_preserves_partial_baseline_and_keep_current(self):
        self.restore_partial_two_product_cart()

    def test_restore_missing_lost_reply_reconciles_without_replay_or_double_attribution(self):
        self.restore_partial_two_product_cart(lose_reply=True)

    def test_clear_managed_cart_uses_batches_digest_and_cached_receipt_after_disable(self):
        self.assertEqual(self.call(self.managed_request())[0], 0)
        code, stale = self.call({"operation": "cart", "action": "clear", "cart_digest": "0" * 64})
        self.assertEqual(code, 1, stale)
        self.assertEqual((self.quantity, self.writes), (3, 2))
        request, command_id = self.clear_request(), str(uuid.uuid4())
        code, cleared = self.call(request, command_id)
        self.assertEqual(code, 0, cleared)
        self.assertTrue(cleared["result"]["cleared"])
        self.assertEqual((self.quantity, self.writes), (0, 4))
        self.assertNotIn("cart_plan", self.state())
        self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                    "browser_binding": self.binding})[0], 0)
        before, frames = self.files(), list(self.frames)
        self.assertEqual(self.call(request, command_id), (0, cleared))
        self.assertEqual((self.files(), self.frames), (before, frames))
        code, blocked = self.call(request)
        self.assertEqual(code, 1, blocked)
        self.assertEqual((self.files(), self.frames), (before, frames))

    def test_clear_lost_final_batch_reply_stays_fenced_with_empty_cart(self):
        self.assertEqual(self.call(self.managed_request())[0], 0)
        request = self.clear_request()
        def lose_final(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "manipulate_cart" and self.quantity == 0 else reply
        self.call(request, host=lose_final)
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual((self.quantity, self.writes), (0, 4))
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, recovered)
        self.assertIn("still uncertain", recovered["error"])
        self.assertEqual((self.quantity, self.writes), (0, 4))
        self.assertIn("pending_cart_change", self.state())
        self.assertIn("cart_plan", self.state())

    def test_clear_partial_batch_loss_preserves_pending_and_never_resends(self):
        self.assertEqual(self.call(self.managed_request())[0], 0)
        request = self.clear_request()
        def partial(frame):
            if frame["operation"] == "manipulate_cart":
                self.quantity -= 1
                self.writes += 1
                return None
            return self.host(frame)
        self.call(request, host=partial)
        pending = self.state()["pending_cart_change"]
        self.assertEqual((self.quantity, self.writes), (2, 3))
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, recovered)
        self.assertEqual(self.state()["pending_cart_change"], pending)
        code, blocked = self.call(request)
        self.assertEqual(code, 1, blocked)
        self.assertEqual((self.quantity, self.writes), (2, 3))
        self.assertEqual(self.state()["pending_cart_change"], pending)

    def test_managed_menu_uses_complete_search_and_verified_batches(self):
        request = self.managed_request()
        command_id = str(uuid.uuid4())
        code, applied = self.call(request, command_id)
        self.assertEqual(code, 0, applied)
        self.assertTrue(applied["result"]["applied"], applied)
        self.assertEqual((self.quantity, self.writes), (3, 2))
        state = self.state()
        self.assertNotIn("pending_cart_change", state)
        self.assertNotIn("managed_product_apply_fence", state)
        self.assertEqual(state["cart_plan"]["added_quantities"], {PRODUCT: 3})
        self.assertEqual(state["cart_plan"]["product_plan_digest"], request["product_plan_digest"])
        self.assertIn("product_plan_authority", state["cart_plan"])
        before, frames = self.files(), list(self.frames)
        code, cached = self.call(request, command_id)
        self.assertEqual((code, cached), (0, applied))
        self.assertEqual((self.files(), self.frames), (before, frames))

    def test_managed_lost_second_batch_reply_reconciles_without_double_allocation(self):
        request = self.managed_request()
        def lose_second(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "manipulate_cart" and self.writes == 2 else reply
        code, result = self.call(request, host=lose_second)
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual((self.quantity, self.writes), (3, 2))
        self.assertEqual(self.state()["pending_cart_change"]["native_managed"]["verified"], {PRODUCT: 2})
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, recovered)
        self.assertIn("still uncertain", recovered["error"])
        self.assertEqual(self.writes, 2)
        state = self.state()
        self.assertEqual(state["pending_cart_change"]["native_managed"]["verified"], {PRODUCT: 2})
        self.assertNotIn("dispatch_finished", state["pending_cart_change"])
        self.assertIn("managed_product_apply_fence", state)
        code, blocked = self.call(self.ensure(4))
        self.assertEqual(code, 1, blocked)
        self.assertEqual(self.writes, 2)

    def test_partial_managed_dispatch_protects_unconfirmed_units_as_baseline(self):
        request = self.managed_request()
        def partial(frame):
            if frame["operation"] == "manipulate_cart":
                self.assertEqual(self.state()["pending_cart_change"]["before"], {})
                self.quantity, self.writes = 1, self.writes + 1
                return None
            return self.host(frame)
        self.call(request, host=partial)
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, recovered)
        self.assertIn("still uncertain", recovered["error"])
        state = self.state()
        self.assertEqual(state["cart_plan"]["added_quantities"], {})
        self.assertIn("pending_cart_change", state)
        self.assertEqual(self.writes, 1)
        code, decision = self.call({"operation": "cart", "action": "reconcile", "decision": "keep_current",
                                    "menu_ref": state["cart_plan"]["menu_ref"],
                                    "cart_digest": state["cart_plan"]["pending_cart_digest"],
                                    "accept_missing_product_ids": [PRODUCT]})
        self.assertEqual(code, 1, decision)
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 1)

    def test_managed_boundaries_block_before_intent_or_dispatch(self):
        before, frames = self.files(), list(self.frames)
        for request in ({"operation": "cart", "action": "ensure", "_restore_missing_cart_digest": "a" * 64},
                        {"operation": "products", "action": "apply", "_restore_missing_cart_digest": "a" * 64},
                        {"operation": "products", "action": "apply", "partial_apply": True},
                        {"operation": "products", "action": "apply", "restore_missing": "true", "cart_digest": "a" * 64},
                        {"operation": "products", "action": "apply", "restore_missing": True},
                        {"operation": "products", "action": "apply", "cart_digest": "a" * 64},
                        {"operation": "products", "action": "prepare", "restore_missing": True, "cart_digest": "a" * 64},
                        {"operation": "cart", "action": "reconcile", "decision": "restore_missing"},
                        {"operation": "cart", "action": "reconcile", "decision": "keep_current", "exclude_product_ids": [PRODUCT]}):
            code, result = self.call(request)
            self.assertEqual(code, 1, result)
            self.assertEqual((self.files(), self.frames), (before, frames))
        policy = {"operation": "native_cart_policy", "action": "set", "enabled": False,
                  "browser_binding": self.binding}
        self.assertEqual(self.call(policy)[0], 0)
        before, frames = self.files(), list(self.frames)
        code, result = self.call({"operation": "products", "action": "apply"})
        self.assertEqual(code, 1, result)
        self.assertEqual((self.files(), self.frames), (before, frames))

    def test_finalization_crash_preserves_only_exact_committed_plan(self):
        request = self.managed_request()
        journals = []
        def retain_journal(frame):
            reply = self.host(frame)
            if frame["operation"] == "manipulate_cart":
                journals.append(self.state()["pending_cart_change"])
            return reply
        code, applied = self.call(request, host=retain_journal)
        self.assertEqual(code, 0, applied)
        self.assertTrue(applied["result"]["applied"])
        completed = self.state()
        # Persisted final batch + committed core plan models process loss at
        # the narrow boundary before the adapter removes its journal.
        journal = journals[-1]
        journal["native_managed"]["verified"] = journal["expected"]
        for exact in (True, False):
            with self.subTest(exact_product_identity=exact):
                state = json.loads(json.dumps(completed))
                state["pending_cart_change"] = json.loads(json.dumps(journal))
                if not exact:
                    state["pending_cart_change"]["native_managed"]["product_plan_digest"] = "c" * 64
                (self.root / "state/state.json").write_text(json.dumps(state))
                code, read = self.call({"operation": "cart", "action": "get"})
                self.assertEqual(code, 0, read)
                self.assertTrue(read["result"]["cart_write_pending"])
                self.assertEqual(self.state()["pending_cart_change"], state["pending_cart_change"])
                code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
                self.assertEqual(code, 0, recovered)
                recovered_state = self.state()
                self.assertNotIn("pending_cart_change", recovered_state)
                self.assertEqual(recovered_state["cart_plan"]["added_quantities"], {PRODUCT: 3})
                self.assertEqual(self.writes, 2)
                if exact:
                    self.assertEqual(recovered_state["cart_plan"], completed["cart_plan"])
                    self.assertNotIn("managed_product_apply_fence", recovered_state)
                else:
                    self.assertEqual(recovered_state["cart_plan"]["status"], "needs_input")
                    self.assertNotIn("product_plan_authority", recovered_state["cart_plan"])
                    self.assertIn("managed_product_apply_fence", recovered_state)

    def test_native_search_rejects_selected_card_as_ranked_scope(self):
        request = self.managed_request()
        for invalid in ("selected_card", "personalized_missing_sort", "personalized_wrong_sort", PRODUCT + "?other=1", "/varer/../havregryn-1234567890123",
                        "/varer/%2e%2e/havregryn-1234567890123", "/varer/%bad%/havregryn-1234567890123"):
            with self.subTest(invalid_search_scope_or_path=invalid):
                def selected_card(frame):
                    reply = self.host(frame)
                    if frame["operation"] == "product_search":
                        if invalid.startswith("personalized_"):
                            reply["result"]["semantics"] = "bounded_personalized"
                            if invalid == "personalized_wrong_sort":
                                reply["result"]["sort_label"] = "Varegruppe"
                        elif invalid == "selected_card":
                            reply["result"]["semantics"] = invalid
                        else:
                            reply["result"]["products"][0]["product_id"] = invalid
                    return reply
                code, result = self.call({"operation": "products", "action": "prepare",
                                          "menu_ref": request["menu_ref"],
                                          "candidate_approvals": request["candidate_approvals"]}, host=selected_card)
                self.assertEqual(code, 0, result)
                plan = result["result"]["product_plan"]
                self.assertNotEqual(plan["status"], "prepared")
                self.assertIn("provider_search_unavailable_or_scope_changed",
                              [row["reason"] for row in plan["unresolved_requirements"]])
                self.assertEqual(self.writes, 0)

    def test_native_catalog_product_and_recipe_search_are_bound_reads(self):
        code, products = self.call({"operation": "catalog", "action": "products", "query": "havregryn"},
                                   host=lambda frame: self.host(frame, product_window_minimum=100))
        self.assertEqual(code, 0, products)
        self.assertEqual(products["result"]["products"][0]["product_id"], PRODUCT)
        self.assertEqual(products["result"]["scope"]["backend_freshness"], "unverified")
        self.assertEqual(products["result"]["scope"]["evidence_kind"], "host_attested_rendered_ui")
        self.assertEqual(self.frames[-1]["effect"], "read")

        request = {"operation": "catalog", "action": "recipes", "query": "tomatsuppe", "limit": 2}
        found = {"source_url": "https://meny.no/sok?query=tomatsuppe&expanded=recipes", "query": "tomatsuppe",
                 "authenticated": True, "ready": True, "heading_count": 1, "displayed_count": 1,
                 "empty": False, "recipes": [{"recipe_id": "/oppskrifter/suppe/tomatsuppe", "name": "Tomatsuppe"}]}

        def host(frame, result=found):
            self.assertEqual((frame["operation"], frame["effect"]), ("recipe_search", "read"))
            self.assertEqual(frame["arguments"], {"query": "tomatsuppe", "page": 1, "size": 2})
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

        code, recipes = self.call(request, host=host)
        self.assertEqual(code, 0, recipes)
        self.assertEqual(recipes["result"]["scope"]["backend_freshness"], "unverified")
        self.assertEqual(recipes["result"]["recipes"][0]["recipe_url"], "https://meny.no/oppskrifter/suppe/tomatsuppe")
        for changed in ({"authenticated": False}, {"recipes": [], "empty": True},
                        {"source_url": "https://meny.no/sok?query=other&expanded=recipes"}):
            code, rejected = self.call(request, host=lambda frame: host(frame, {**found, **changed}))
            self.assertEqual(code, 1, rejected)
            self.assertIn("search scope", rejected["error"])
        unusable = {**found, "recipes": [{"recipe_id": "/oppskrifter/tomatsuppe%3F", "name": "Tomatsuppe"}]}
        code, rejected = self.call(request, host=lambda frame: host(frame, unusable))
        self.assertEqual(code, 1, rejected)
        self.assertIn("exact recipe search path", rejected["error"])
        self.assertEqual(self.writes, 0)

    def test_core_recipe_menu_and_command_recovery_without_provider(self):
        recipe = {"name": "Synthetic oats", "portions": 2,
                  "ingredients": [{"raw": "100 g havregryn", "item": "havregryn", "quantity": 100,
                                   "unit": "g", "scalable": True}], "steps": ["Cook the oats."],
                  "source": {"kind": "user", "publisher": "Synthetic kitchen", "relationship": "user_supplied"},
                  "rights": {"storage": "full", "credit": "Synthetic test"}}
        command_id = str(uuid.uuid4())
        request = {"operation": "recipes", "action": "save", "recipe": recipe,
                   "idempotency_key": "synthetic-native-oats"}
        code, saved = self.call(request, command_id)
        self.assertEqual(code, 0, saved)
        before = self.files()
        code, cached = self.call(request, command_id)
        self.assertEqual(code, 0, cached)
        self.assertEqual(saved, cached)
        self.assertEqual(before, self.files())
        ref = saved["result"]["recipe"]
        menu = {"week": "2026-W41", "dishes": [{"recipe_ref": {"id": ref["id"], "revision": ref["revision"]},
                                                       "portions": 6}],
                "schedule": [{"day": "2026-10-06", "meal": recipe["name"], "portions": 6}]}
        code, result = self.call({"operation": "menu", "action": "save", "menu": menu})
        self.assertEqual(code, 0, result)
        code, result = self.call({"operation": "menu", "action": "get"})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["menu"]["dishes"][0]["ingredients"][0]["quantity"], 300)
        self.assertEqual(self.frames, [])

        code, listed = self.call({"operation": "shopping_list", "action": "get"})
        self.assertEqual(code, 0, listed)
        self.assertEqual(listed["result"]["items"][0]["quantity"], {"numerator": 300, "denominator": 1})
        self.assertEqual(self.frames, [])
        match = {"operation": "shopping_list", "action": "match", "list_ref": listed["result"]["list_ref"]}
        code, stale = self.call({**match, "list_ref": {}})
        self.assertEqual(code, 1, stale)
        self.assertIn("shopping list changed", stale["error"])
        self.assertEqual(self.frames, [])
        code, matched = self.call(match)
        self.assertEqual(code, 0, matched)
        self.assertIn(matched["result"]["matching_status"], {"prepared", "needs_input"})
        self.assertEqual(matched["result"]["product_result"]["menu_ref"], listed["result"]["menu_ref"])
        self.assertFalse(matched["result"]["cart_changed"])
        self.assertTrue(any(frame["operation"] == "product_search" for frame in self.frames))
        self.assertTrue(all(frame["effect"] == "read" for frame in self.frames))
        self.assertEqual(self.writes, 0)

    def test_lost_write_reply_survives_restart_and_only_reconciles_original(self):
        def lose_write(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "manipulate_cart" else reply
        command_id = str(uuid.uuid4())
        code, result = self.call(self.ensure(), command_id, lose_write)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.quantity, 1)
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.state()["pending_cart_change"]["expected"], {PRODUCT: 1})
        self.assertEqual(self.inspect_cart(), {"pending": True, "writes_enabled": True,
                                              "dispatch_evidence": "frame_prepared", "core_acknowledged": False})
        before = self.files()
        count = len(self.frames)
        code, cached = self.call(self.ensure(), command_id)
        self.assertEqual(code, 1, cached)
        self.assertEqual(result, cached)
        self.assertEqual(before, self.files())
        self.assertEqual(len(self.frames), count)
        code, blocked = self.call(self.ensure(2))
        self.assertEqual(code, 1, blocked)
        self.assertEqual(self.writes, 1)
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, recovered)
        self.assertIn("still uncertain", recovered["error"])
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.quantity, 1)

    def test_saved_host_ack_recovers_managed_batch_after_restart_with_original_id(self):
        request = self.managed_request()
        command_id = str(uuid.uuid4())
        launch = f"""
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session
original = dots_session.publish_native_record
def fail_after_ack(path, record):
    original(path, record)
    if path.name == "ack.json":
        raise OSError("fixture interrupted after saving the original host acknowledgement")
dots_session.publish_native_record = fail_after_ack
raise SystemExit(dots_session.main())
"""
        code, result = self.run_session("call", {"request_id": command_id, "request": request},
                                        launch_code=launch)
        self.assertEqual(code, 1, result)
        self.assertEqual((self.quantity, self.writes), (2, 1))
        self.assertEqual(self.inspect_cart(), {"pending": True, "writes_enabled": True,
                                              "dispatch_evidence": "host_acknowledged", "core_acknowledged": False})
        code, result = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, result)
        operation_id = result["result"]["operation_id"]
        reconcile = {"operation": "cart", "action": "reconcile_change", "operation_id": operation_id}
        code, result = self.call({**reconcile, "operation_id": "wrong-operation"})
        self.assertEqual(code, 1, result)
        self.assertFalse(self.inspect_cart()["core_acknowledged"])

        def changed_tab(frame):
            reply = self.host(frame)
            reply["browser_binding"] = {**self.binding, "tab_id": "synthetic-different-tab"}
            return reply

        code, result = self.call(reconcile, host=changed_tab)
        self.assertEqual(code, 1, result)
        self.assertTrue(self.inspect_cart()["core_acknowledged"])
        self.frames.clear()
        code, result = self.call(reconcile)
        self.assertEqual(code, 0, result)
        self.assertEqual([frame["operation"] for frame in self.frames], ["verify_new_cart", "get_cart"])
        self.assertFalse(self.inspect_cart()["pending"])
        self.assertEqual((self.quantity, self.writes), (2, 1))

    def test_unchanged_cart_cannot_retire_a_native_write_without_its_ending(self):
        def lose_reply_before_click(frame):
            if frame["operation"] == "manipulate_cart":
                return None
            return self.host(frame)

        command_id = str(uuid.uuid4())
        code, original = self.call(self.ensure(), command_id, lose_reply_before_click)
        self.assertEqual(code, 1, original)
        pending = self.state()["pending_cart_change"]
        # Older installations kept the pending cart but had no dispatch audit.
        shutil.rmtree(self.root / "state/native-cart-dispatch")
        self.assertEqual(self.inspect_cart(), {"pending": True, "writes_enabled": True,
                                              "dispatch_evidence": "no_frame_record", "core_acknowledged": False})
        self.frames.clear()
        code, readback = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, readback)
        shown = readback["result"]
        self.assertEqual(shown["count"], 0)
        self.assertEqual(shown["operation_id"], pending["operation_id"])
        self.assertTrue(shown["cart_write_pending"])
        self.assertNotIn("accept_current_available", shown)
        code, check = self.call({"operation": "cart", "action": "reconcile_change",
                                 "operation_id": pending["operation_id"]})
        self.assertEqual(code, 1, check)
        self.assertIn("the original dispatch ending and bound readback", check["error"])
        code, blocked = self.call({"operation": "cart", "action": "accept_current",
                                   "operation_id": pending["operation_id"], "cart_digest": shown["cart_digest"]})
        self.assertEqual(code, 1, blocked)
        self.assertEqual(self.call(self.ensure(2))[0], 1)
        self.assertEqual([frame["operation"] for frame in self.frames],
                         ["get_cart", "verify_new_cart", "get_cart"])
        self.assertEqual(self.call(self.ensure(), command_id), (1, original))
        for request in ({"operation": "orders"}, {"operation": "orders", "action": "get", "order_id": "123456"},
                        {"operation": "catalog", "action": "products", "query": "havregryn"}):
            with self.subTest(request=request):
                frame_count = len(self.frames)
                code, blocked = self.call(request)
                self.assertEqual(code, 1, blocked)
                self.assertIn("a cart write is uncertain", blocked["error"])
                self.assertEqual(len(self.frames), frame_count)
        self.assertEqual(self.state()["pending_cart_change"], pending)
        self.assertEqual(self.writes, 0)

    def test_multibatch_ensure_and_binding_drift_never_clear_pending(self):
        code, result = self.call(self.ensure(3))
        self.assertEqual(code, 0, result)
        self.assertEqual(self.quantity, 3)
        self.assertEqual(self.writes, 2)  # Existing core two-click batches, then one.
        def lose_write(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "manipulate_cart" else reply
        code, result = self.call(self.ensure(4), host=lose_write)
        self.assertEqual(code, 1, result)
        pending = self.state()["pending_cart_change"]
        def wrong_identity(frame):
            reply = self.host(frame)
            reply["browser_binding"] = {**self.binding, "account_sha256": "c" * 64}
            return reply
        code, result = self.call({"operation": "cart", "action": "reconcile_change"}, host=wrong_identity)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.state()["pending_cart_change"], pending)
        self.assertEqual(self.writes, 3)
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({**self.config, "browser_binding": {**self.binding, "account_sha256": "c" * 64}}))
        before = self.files()
        code, result = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, result)
        self.assertEqual(before, self.files())
        self.assertEqual(self.writes, 3)

    def test_missing_originals_conflicts_and_partial_command_never_initialize_or_replay(self):
        code, result = self.call({"operation": "checkout", "action": "confirm"})
        self.assertEqual(code, 1, result)
        command_id = str(uuid.uuid4())
        record = self.root / "calls" / command_id
        record.mkdir(mode=0o700)
        value = {"request_id": command_id, "request": {"operation": "health"}}
        import hashlib
        intent = {"input": value, "config_sha256": hashlib.sha256((self.root / "config.json").read_bytes()).hexdigest()}
        (record / "intent.json").write_text(json.dumps(intent, sort_keys=True, ensure_ascii=False))
        before = self.files()
        code, result = self.call(value["request"], command_id)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(before, self.files())
        code, result = self.call({"operation": "profile"}, command_id)
        self.assertEqual(code, 1, result)
        self.assertEqual(before, self.files())
        state = self.root / "state/state.json"
        state.rename(self.root / "retained-state.json")
        before = self.files()
        code, result = self.call({"operation": "health"})
        self.assertEqual(code, 1, result)
        self.assertFalse(state.exists())
        self.assertEqual(before, self.files())

    def delivery_host(self, frame):
        if frame["operation"] != "get_delivery_slots":
            return self.host(frame)
        lifetime = (datetime.fromisoformat(frame["expires_at"])
                    - datetime.fromisoformat(frame["emitted_at"])).total_seconds()
        self.assertGreater(lifetime, 110)
        self.assertLessEqual(lifetime, 120)
        label = "fra 49 kr fra 49 kroner, 6. oktober klokka 09:00 til 12:00"
        return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "result": {"authenticated": True, "ready": True,
                           "source_url": "https://meny.no/varer", "dialog_count": 1,
                           "slots": [{"slot_id": label, "display": label, "date": "2026-10-06",
                                      "start": "09:00", "end": "12:00", "selected": False}]}}

    def rendered_orders_host(self, frame, *, binding=None, max_lifetime=60):
        self.assertEqual(frame["browser_binding"], binding or self.binding)
        self.assertEqual(frame["effect"], "read")
        self.assertLessEqual((datetime.fromisoformat(frame["expires_at"])
                            - datetime.fromisoformat(frame["emitted_at"])).total_seconds(), max_lifetime)
        identity = frame["arguments"].get("order_number", "123456")
        path = f"/trumf-profil/nettbutikk/bestilling/{identity}"
        location = {"origin": "https://meny.no", "path": path,
                    "query_keys": ["archived", "mworderid"], "hash": ""}
        result = {"authenticated": True, "authenticated_count": 1, "ready": True,
                  "main_count": 1, "heading_count": 1, "source_origin": "https://meny.no"}
        if frame["operation"] == "get_orders":
            result.update(source_path="/trumf-profil/nettbutikk", source_query_keys=[],
                          source_hash="#/bestillinger", heading="Bestillinger fra de siste 6 måneder",
                          table_count=1, columns=["BESTILLINGSKODE", "STATUS", "UTLEVERING", "TID", "SUM"],
                          rendered_row_count=1, rows_complete=True, pagination_count=0,
                          orders=[{"order_number": identity, "cell_count": 5, "links": [location, dict(location)],
                                   "status_marker": "LEVERT", "delivery_display": "Synthetic delivery",
                                   "time_display": "Synthetic time", "sum_display": "80,00 kr"}])
        else:
            self.assertEqual(frame["operation"], "get_order")
            result.update(source_path=path, source_query_keys=location["query_keys"], source_hash="",
                          heading="BESTILLING SYNTHETIC", order_number=identity, status_markers=["Levert"],
                          item_heading="Bestilte varer (40)", item_count=40, item_table_count=1,
                          item_columns=["VARE", "MENGDE"], item_rows_complete=True,
                          products=[{"name": f"Synthetic item {i}", "quantity": 2} for i in range(18)]
                                   + [{"name": "Synthetic last item", "quantity": 4}],
                          amounts={"Betalt beløp (kort)": "80,00 kr"})
        return {"reply_to": frame["call_id"], "browser_binding": binding or self.binding,
                "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

    def test_rendered_orders_keep_qualification_through_core_agent_pages_and_receipts(self):
        code, policy = self.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                 "browser_binding": self.binding})
        self.assertEqual(code, 0, policy)
        before = self.state()
        request = {"operation": "orders"}
        command_id = str(uuid.uuid4())
        code, listed = self.call(request, command_id, self.rendered_orders_host)
        self.assertEqual(code, 0, listed)
        self.assertEqual(listed["result"]["history_scope"], "rendered_last_six_months")
        self.assertEqual(listed["result"]["observation_scope"], "fresh")
        self.assertIsNotNone(datetime.fromisoformat(listed["result"]["observed_at"]).tzinfo)
        self.assertEqual(len(listed["result"]["orders"]), 1)  # Two consistent links are one order.
        frames = len(self.frames)
        code, cached = self.call(request, command_id, self.rendered_orders_host)
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["result"], {**listed["result"], "observation_scope": "historical"})
        stored = json.loads((self.root / "calls" / command_id / "result.json").read_text())
        self.assertEqual(stored["result"], cached["result"])
        self.assertEqual(len(self.frames), frames)
        code, detail = self.call({"operation": "orders", "action": "get", "order_id": "123456"},
                                 host=self.rendered_orders_host)
        self.assertEqual(code, 0, detail)
        for value in (listed["result"], listed["result"]["orders"][0], detail["result"],
                      detail["result"]["order"], detail["result"]["tracking"]):
            self.assertEqual(value["evidence_kind"], "host_attested_rendered_ui")
            self.assertEqual(value["backend_freshness"], "unverified")
        order = detail["result"]["order"]
        self.assertEqual(order["receipt_layout"], "unclassified")
        self.assertEqual(detail["result"]["observation_scope"], "fresh")
        self.assertEqual(detail["result"]["observed_at"], order["observed_at"])
        self.assertIsNone(order["order_total"])
        self.assertEqual(order["payment_status"], "unknown")
        self.assertNotIn("grossAmount", order)
        self.assertEqual(order["amount_displays"], {"Betalt beløp (kort)": "80,00 kr"})
        code, projected = self.call({"operation": "orders", "action": "get", "order_id": "123456",
                                    "response_view": "agent", "view_offset": 18, "view_limit": 1},
                                    host=self.rendered_orders_host)
        self.assertEqual(code, 0, projected)
        view = projected["result"]
        self.assertEqual(view["observation_scope"], "fresh")
        self.assertEqual(view["order_items"]["observed_at"], view["observed_at"])
        self.assertEqual(view["order_items"]["items"][0]["quantity"], 4)
        self.assertEqual(view["order_items"]["backend_freshness"], "unverified")
        self.assertEqual(view["order"]["receipt_layout"], "unclassified")
        self.assertEqual(view["order"]["tracking"]["backend_freshness"], "unverified")
        self.assertIn("unverified", view["next"])
        for key in ("profile", "menu", "pending_cart_change", "cart_plan", "native_cart_writes_enabled"):
            self.assertEqual(before.get(key), self.state().get(key))
        self.assertEqual(self.writes, 0)

    def test_native_meny_order_list_replays_older_receipt_without_inventing_a_timestamp(self):
        request = {"operation": "orders", "action": "list", "response_view": "agent"}
        command_id = str(uuid.uuid4())
        code, listed = self.call(request, command_id, self.rendered_orders_host)
        self.assertEqual(code, 0, listed)
        view = listed["result"]
        self.assertEqual(view["observation_scope"], "fresh")
        self.assertEqual(view["observed_at"], view["orders"]["observed_at"])
        view.pop("observation_scope")
        view.pop("observed_at")
        view["orders"].pop("observed_at")
        (self.root / "calls" / command_id / "result.json").write_text(json.dumps({"ok": True, "result": view}))
        code, cached = self.call(request, command_id, self.rendered_orders_host)
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["result"], {**view, "observation_scope": "historical"})
        self.assertEqual([frame["operation"] for frame in self.frames], ["get_orders"])

    def test_rendered_orders_reject_missing_scope_identity_and_incomplete_goods(self):
        cases = [("list", {"orders": [], "rendered_row_count": 0}),
                 ("list", {"rows_complete": False}), ("list", {"pagination_count": 1}),
                 ("list", {"heading": "Loading"}), ("list", {"authenticated_count": 2}),
                 ("get", {"order_number": "987654"}), ("get", {"source_query_keys": ["edit"]}),
                 ("get", {"item_count": 41, "item_heading": "Bestilte varer (41)"}),
                 ("get", {"item_rows_complete": False}), ("get", {"status_markers": ["Levert", "Bekreftet"]}),
                 ("get", {"amounts": {"Reservert beløp": "80,00 kr"}})]
        for action, changes in cases:
            with self.subTest(action=action, changes=changes):
                def changed(frame):
                    reply = self.rendered_orders_host(frame)
                    reply["result"].update(changes)
                    return reply
                request = {"operation": "orders", "action": action}
                if action == "get":
                    request["order_id"] = "123456"
                code, result = self.call(request, host=changed)
                self.assertEqual(code, 1, result)
        def conflicting_link(frame):
            reply = self.rendered_orders_host(frame)
            reply["result"]["orders"][0]["links"][1]["path"] = "/trumf-profil/nettbutikk/bestilling/987654"
            return reply
        self.assertEqual(self.call({"operation": "orders"}, host=conflicting_link)[0], 1)
        self.assertEqual(self.writes, 0)
        self.assertIsNone(self.state().get("pending_cart_change"))

    def current_order_layout_host(self, frame, **kwargs):
        response = self.rendered_orders_host(frame, **kwargs)
        details = response["result"]
        if frame["operation"] == "get_orders":
            details["columns"].append("")
            details["table_class"] = "ws-order-history-table"
            details["orders"][0].update(cell_count=6, receipt_cell_class="ws-order-history-table__receipt",
                                        receipt_label="Se kvittering", same_archived_url=True)
        else:
            details.update(source_archived=True, order_number_label="Ordrenummer", heading_matches_pickup_code=True,
                           item_table_class="ws-order-details-cart", item_disclosure_expanded=True)
        return response

    def prepare_legacy_pending_cart(self, *, command_id=None, dispatched=False, retain_dispatch=False):
        def lose_reply(frame):
            if frame["operation"] == "manipulate_cart":
                if dispatched:
                    self.host(frame)
                return None
            return self.host(frame)

        code, lost = self.call(self.ensure(), command_id, host=lose_reply)
        self.assertEqual(code, 1, lost)
        # This fixture represents source from before it could mark new native writes.
        saved = self.state()
        saved.pop("native_cart_dispatch_protocol")
        (self.root / "state" / "state.json").write_text(json.dumps(saved))
        if not retain_dispatch:
            shutil.rmtree(self.root / "state/native-cart-dispatch")
        code, disabled = self.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                    "browser_binding": self.binding})
        self.assertEqual(code, 0, disabled)
        self.frames.clear()
        return self.inspect_cart()

    def replacement_observation_host(self, frame, *, tab_id="synthetic-observation-tab"):
        target = {"origin": self.binding["origin"], "browser_id": self.binding["browser_id"],
                  "tab_id": tab_id}
        identity = {key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")}
        self.assertEqual(frame["browser_binding"], target)
        self.assertEqual(frame["effect"], "read")
        self.assertEqual(frame["scope"], "current_account_observation")
        self.assertNotIn("before_quantities", frame)
        self.assertNotIn("expected_quantities", frame)
        if frame["operation"] == "verify_observation_context":
            return {"reply_to": frame["call_id"], "browser_binding": target,
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "result": {**identity, "authenticated": True, "new_cart": True}}
        if frame["operation"] == "get_cart":
            reply = {"reply_to": frame["call_id"], "browser_binding": target,
                     "observed_at": datetime.now(timezone.utc).isoformat(),
                     "result": {"source_url": "https://meny.no/varer", "new_cart": True, "snapshot": self.snapshot()}}
        else:
            reply = self.current_order_layout_host(frame, binding=target, max_lifetime=120)
        reply["result"] = {"verified_context": {**identity, "account_verified_before_and_after": True},
                           "observation": reply["result"]}
        return reply

    def observe_current(self, request, *, tab_id="synthetic-observation-tab", host=None):
        return self.run_session("observe", {"tab_id": tab_id, "request": request},
                                host or self.replacement_observation_host)

    def test_idle_order_observation_uses_a_locked_temporary_tab_and_replays_exact_receipts(self):
        from clients.dots_session import tab_target
        tab = "synthetic-observation-tab"
        registry = self.home / ".meal-concierge-dots-targets"
        owners = {p.name: p.read_bytes() for p in registry.glob("*.json")}
        state_file = self.root / "state/state.json"
        state_file.write_text(json.dumps({**self.state(), "native_meny_edit": {"status": "edit_observed"}}))
        before = self.files()
        for fields, operation in (({}, "get_orders"), ({"action": "list", "limit": 1}, "get_orders"),
                                  ({"action": "get", "order_id": "123456", "response_view": "agent"}, "get_order")):
            with self.subTest(fields=fields):
                command_id = str(uuid.uuid4())
                request = {"operation": "orders", "observation_tab_id": tab, **fields}
                times = {}
                def host(frame):
                    self.assertEqual(frame["command_id"], command_id)
                    for name in ("account_sha256", "cart_context_sha256"):
                        self.assertNotIn(self.binding[name], json.dumps(frame))
                    # Neither another command nor another household may overlap this observation.
                    for lock in (self.root / "command.lock", registry / (tab_target(self.binding, tab) + ".lock")):
                        with lock.open("r+b") as stream, self.assertRaises(BlockingIOError):
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    reply = self.replacement_observation_host(frame)
                    times[frame["operation"]] = reply["observed_at"]
                    return reply

                self.frames.clear()
                code, fresh = self.call(request, command_id, host)
                self.assertEqual(code, 0, fresh)
                self.assertEqual([frame["operation"] for frame in self.frames], ["verify_observation_context", operation])
                self.assertEqual(self.frames[-1]["arguments"], {"page": 1, "size": fields.get("limit", 5)}
                                 if operation == "get_orders" else {"order_number": "123456"})
                view = fresh["result"]
                self.assertEqual(view["observation_scope"], "fresh")
                self.assertEqual(view["observed_at"], times[operation])
                if operation == "get_order":
                    self.assertEqual(view["order"]["receipt_layout"], "archived")
                    self.assertEqual(view["order_items"]["observed_at"], times[operation])
                else:
                    self.assertEqual(view["orders"][0]["order_number"], "123456")
                target = self.root / "calls" / command_id
                self.assertEqual(json.loads((target / "intent.json").read_text())["input"]["request"], request)
                self.frames.clear()
                code, cached = self.call(request, command_id)
                self.assertEqual(code, 0, cached)
                self.assertEqual(cached["result"], {**view, "observation_scope": "historical"})
                self.assertEqual(json.loads((target / "result.json").read_text())["result"], cached["result"])
                self.assertEqual(self.call({**request, "observation_tab_id": "different-tab"}, command_id)[0], 1)
                self.assertEqual(self.frames, [])
        self.assertEqual({k: v for k, v in self.files().items() if not k.startswith("calls/")},
                         {k: v for k, v in before.items() if not k.startswith("calls/")})
        self.assertEqual({p.name: p.read_bytes() for p in registry.glob("*.json")}, owners)
        self.assertEqual(self.writes, 0)

    def test_idle_order_observation_rejects_other_requests_targets_and_active_guards(self):
        tab = "synthetic-observation-tab"
        observe = {"operation": "orders", "observation_tab_id": tab}
        route_error = "requires an order read or a supported recovery action"
        fields_error = "unsupported or missing observation fields"
        for request, reason in (
                ({"operation": "health"}, route_error), (self.ensure(), route_error),
                ({"operation": "native_cart_policy", "action": "set", "enabled": True, "browser_binding": self.binding},
                 route_error),
                ({"operation": "orders", "action": "cancel_prepare", "order_id": "123456"}, fields_error),
                ({"operation": "checkout", "action": "prepare_native"}, fields_error),
                ({"operation": "orders", "action": "change_handoff", "order_id": "123456"}, route_error)):
            with self.subTest(request=request):
                code, refused = self.call({**request, "observation_tab_id": tab})
                self.assertEqual(code, 1, refused)
                self.assertIn(reason, refused["error"])
        for bad_tab, reason in ((self.binding["tab_id"], "requires a separate tab"),
                                ("", "distinct native cloud observation tab"), (None, "distinct native cloud observation tab")):
            code, refused = self.call({**observe, "observation_tab_id": bad_tab})
            self.assertEqual(code, 1, refused)
            self.assertIn(reason, refused["error"])
        original = self.root
        self.root = original.with_name("other-household")
        other = {**self.binding, "tab_id": "another-households-tab", "account_sha256": "c" * 64}
        try:
            self.assertEqual(self.run_session("init", {**self.config, "browser_binding": other})[0], 0)
        finally:
            self.root = original
        code, refused = self.call({**observe, "observation_tab_id": other["tab_id"]})
        self.assertEqual(code, 1, refused)
        self.assertIn("already belongs", refused["error"])
        state_file = original / "state/state.json"
        idle = self.state()
        for version in (idle["version"] - 1, float(idle["version"])):
            with self.subTest(version=version):
                state_file.write_text(json.dumps({**idle, "version": version}))
                old_files = self.files()
                command_id = str(uuid.uuid4())
                code, refused = self.call(observe, command_id)
                self.assertEqual(code, 1, refused)
                self.assertIn("compatible MENY household state version", refused["error"])
                self.assertFalse((original / "calls" / command_id).exists())
                self.assertEqual(self.files(), old_files)
        expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        idle_guard = "resolve the original MENY operation"
        for key, value, reason in (
                ("native_meny_edit", {"status": "edit_draft"}, "keep the original MENY edit tab"),
                ("native_delivery_selection", {"status": "dispatching"}, idle_guard),
                ("native_delivery_selection", {"status": "delivery_review", "expires_at": expires}, idle_guard),
                ("native_meny_checkout", {"status": "checkout_review", "expires_at": expires}, idle_guard),
                ("native_meny_checkout", {"status": "checkout_pending"}, idle_guard),
                ("pending_checkout", {"status": "awaiting_confirmation"}, idle_guard),
                ("pending_checkout", {"status": "uncertain", "native_meny_payment": "synthetic"},
                 "reconcile the original MENY payment"),
                ("pending_cancellation", {"status": "awaiting_confirmation"}, idle_guard),
                ("pending_cancellation", {"status": "uncertain"}, "reconcile the original MENY cancellation"),
                ("pending_cart_change", {"provider": "meny"}, idle_guard),
                ("order_change", {"status": "active"}, idle_guard),
                ("managed_product_apply_fence", {"started_at": expires}, idle_guard)):
            with self.subTest(key=key, value=value):
                before = json.dumps({**idle, key: value})
                state_file.write_text(before)
                code, refused = self.call(observe)
                self.assertEqual(code, 1, refused)
                self.assertIn(reason, refused["error"])
                self.assertEqual(state_file.read_text(), before)
        self.assertEqual(self.frames, [])
        self.assertEqual(self.writes, 0)

    def test_idle_order_observation_requires_fresh_matching_account_and_exact_receipt(self):
        request = {"operation": "orders", "action": "get", "order_id": "123456",
                   "observation_tab_id": "synthetic-observation-tab"}
        before = self.state()
        for operation, key, value in (("verify_observation_context", "account_sha256", "f" * 64),
                                      ("verify_observation_context", "new_cart", False),
                                      ("get_order", "account_sha256", "f" * 64),
                                      ("get_order", "cart_context_sha256", "e" * 64),
                                      ("get_order", "account_verified_before_and_after", False),
                                      ("get_order", "order_number", "987654")):
            with self.subTest(operation=operation, key=key):
                self.frames.clear()
                def wrong(frame):
                    reply = self.replacement_observation_host(frame)
                    if frame["operation"] == operation:
                        result = reply["result"]
                        if operation == "get_order":
                            result = result["observation" if key == "order_number" else "verified_context"]
                        result[key] = value
                    return reply

                code, refused = self.call(request, host=wrong)
                self.assertEqual(code, 1, refused)
                self.assertNotIn("result", refused)
                self.assertEqual(self.frames[-1]["operation"], operation)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.writes, 0)

    def test_replacement_observation_preserves_the_original_cart_and_orders_guard(self):
        status = self.prepare_legacy_pending_cart()
        self.assertEqual(status, {"pending": True, "writes_enabled": False,
                                  "dispatch_evidence": "no_frame_record", "core_acknowledged": False,
                                  "legacy_reset_digest": status["legacy_reset_digest"]})
        before = self.files()
        registry = self.home / ".meal-concierge-dots-targets"
        owners = {path.name: path.read_bytes() for path in registry.glob("*.json")}
        code, cart = self.observe_current({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, cart)
        self.assertEqual(cart["result"]["cart"]["count"], 0)
        self.assertNotIn("cart_digest", cart["result"])
        code, orders = self.observe_current({"operation": "orders", "action": "list", "include_first_receipt": True})
        self.assertEqual(code, 0, orders)
        result = orders["result"]
        self.assertEqual(result["history"]["rendered_row_count"], 1)
        self.assertEqual(result["first_receipt"]["order_number"], result["history"]["orders"][0]["order_number"])
        self.assertEqual(result["first_receipt"]["receipt_layout"], "archived")
        for observation in (cart["result"], result):
            self.assertEqual(observation["pending_cart_guard"],
                             {key: value for key, value in status.items() if key != "legacy_reset_digest"})
            self.assertEqual(observation["observation_scope"], "current_account")
            self.assertEqual(observation["backend_freshness"], "unverified")
        self.assertEqual([frame["operation"] for frame in self.frames],
                         ["verify_observation_context", "get_cart", "verify_observation_context", "get_orders", "get_order"])
        self.assertEqual(self.frames[-2]["arguments"], {"page": 1, "size": 1})
        self.assertEqual(self.files(), before)
        self.assertEqual({path.name: path.read_bytes() for path in registry.glob("*.json")}, owners)
        self.assertEqual(self.inspect_cart(), status)
        code, denied = self.call({"operation": "orders", "action": "list"})
        self.assertEqual(code, 1, denied)
        self.assertIn("a cart write is uncertain", denied["error"])
        self.assertEqual(self.writes, 0)

    def reset_request(self, status):
        return {"tab_id": "synthetic-observation-tab", "legacy_reset_digest": status["legacy_reset_digest"],
                "accept_unknown_dispatch": True, "original_executor_retired": True}

    def run_reset(self, request, host=None, **kwargs):
        return self.run_session("reset-legacy-cart", request, host or self.replacement_observation_host, **kwargs)

    def test_legacy_reset_reopens_household_and_archives_a_dispatched_lost_reply(self):
        old_apply = self.managed_request()
        old_product_plan_ref = self.prepared_ref
        old_id = str(uuid.uuid4())
        status = self.prepare_legacy_pending_cart(command_id=old_id, dispatched=True)
        self.assertEqual((self.quantity, self.writes), (1, 1))
        self.quantity = 0  # A later cart change makes the current empty cart ambiguous about the old attempt.
        old_state = self.state()
        before = self.files()
        registry = self.home / ".meal-concierge-dots-targets"
        owners = {path.name: path.read_bytes() for path in registry.glob("*.json")}
        request = self.reset_request(status)
        old_policy_id = str(uuid.uuid4())
        old_policy = {"operation": "native_cart_policy", "action": "set", "enabled": False,
                      "browser_binding": self.binding}
        _, old_policy_result = self.call(old_policy, old_policy_id)
        incomplete_id = str(uuid.uuid4())
        self.call({"operation": "health"}, incomplete_id)
        (self.root / "calls" / incomplete_id / "result.json").unlink()
        code, reset = self.run_reset(request)
        self.assertEqual(code, 0, reset)
        self.assertEqual(reset["result"]["status"], "archived_unknown")
        self.assertEqual(reset["result"]["historical_dispatch"], "unknown")
        self.assertFalse(reset["result"]["writes_enabled_at_reset"])
        self.assertEqual([frame["operation"] for frame in self.frames], ["verify_observation_context", "get_cart"])
        self.assertEqual(self.writes, 1)
        after = self.state()
        self.assertNotIn("pending_cart_change", after)
        self.assertEqual(after["native_cart_legacy_reset"]["pending_cart_change"], old_state["pending_cart_change"])
        self.assertNotEqual(after["native_config_sha256"], old_state["native_config_sha256"])
        self.assertNotEqual(after["product_selection_generation"], old_state.get("product_selection_generation"))
        self.assertEqual(after["menu"], old_state["menu"])
        self.assertEqual(after["profile"], old_state["profile"])
        self.assertNotIn(self.prepared_ref, after["menu_planning"]["prepared"])
        current = self.files()
        for name, data in before.items():
            if name != "state/state.json":
                self.assertEqual(current[name], data, name)
        current_owners = {path.name: path.read_bytes() for path in registry.glob("*.json")}
        self.assertEqual(len(current_owners), len(owners) + 1)
        self.assertEqual({name: current_owners[name] for name in owners}, owners)
        self.frames.clear()
        self.assertEqual(self.call(old_policy, old_policy_id), (0, old_policy_result))
        old_result = json.loads(before[f"calls/{old_id}/result.json"])
        self.assertEqual(self.call(self.ensure(), old_id), (1, {"kind": "core_result", **old_result}))
        self.assertEqual(self.call({"operation": "health"}, incomplete_id)[1]["status"], "incomplete")
        self.assertEqual(self.run_reset(request)[1]["result"], {**reset["result"], "idempotent": True})
        self.assertEqual(self.run_reset({**request, "tab_id": "another-tab"})[0], 1)
        self.assertEqual(self.call({**old_policy, "enabled": True})[0], 1)
        self.assertEqual(self.call(self.ensure())[0], 1)
        cleanup = {"operation": "cart", "action": "reconcile_change"}
        self.assertEqual(self.call(cleanup)[1]["result"],
                         {"reconciled": False, "cart_write_pending": False, "status": "no_pending"})
        code, unknown = self.call({**cleanup, "operation_id": old_state["pending_cart_change"]["operation_id"]})
        self.assertEqual(code, 0, unknown)
        self.assertEqual(unknown["result"], {"reconciled": False, "cart_write_pending": False,
                                            "status": "archived_unknown", "historical_dispatch": "unknown"})
        for wrong in (old_id, request["legacy_reset_digest"]):
            code, unmatched = self.call({"operation": "cart", "action": "reconcile_change", "operation_id": wrong})
            self.assertEqual(code, 1, unmatched)
            self.assertIn("no current or recorded MENY cart operation", unmatched["error"])
        self.assertEqual(self.frames, [])
        self.binding = {**self.binding, "tab_id": request["tab_id"]}
        cart_command = str(uuid.uuid4())
        cart_request = {"operation": "cart", "action": "get"}
        code, empty = self.call(cart_request, cart_command)
        self.assertEqual(code, 0, empty)
        self.assertEqual(empty["result"]["count"], 0)
        self.frames.clear()
        self.assertEqual(self.call(cart_request, cart_command), (0, empty))
        self.assertEqual(self.call({**old_policy, "enabled": True, "browser_binding": self.binding})[0], 0)
        self.assertEqual(self.call(old_apply)[0], 1)
        self.assertEqual(self.call({"operation": "products", "action": "apply", "cart_change_requested": True,
                                    "product_plan_ref": old_product_plan_ref,
                                    "product_plan_digest": old_apply["product_plan_digest"]})[0], 1)
        self.assertEqual(self.frames, [])
        menu = after["menu"]
        prepare = {"operation": "products", "action": "prepare",
                   "menu_ref": {key: menu[key] for key in ("menu_id", "revision", "digest")},
                   "candidate_approvals": old_apply["candidate_approvals"]}
        code, fresh = self.call(prepare)
        self.assertEqual(code, 0, fresh)
        code, applied = self.call({"operation": "products", **fresh["result"]["apply_arguments"],
                                   "cart_change_requested": True})
        self.assertEqual(code, 0, applied)
        self.assertTrue(applied["result"]["applied"])
        self.assertEqual((self.quantity, self.writes), (3, 3))

    def test_legacy_reset_refuses_unsafe_baselines_without_removing_the_guard(self):
        status = self.prepare_legacy_pending_cart()
        request = self.reset_request(status)
        for changed in ({"legacy_reset_digest": "0" * 64}, {"accept_unknown_dispatch": False},
                        {"original_executor_retired": False}, {"tab_id": self.binding["tab_id"]}):
            self.assertEqual(self.run_reset({**request, **changed})[0], 1)
        self.assertEqual(self.frames, [])
        before = self.files()
        for unsafe in ("wrong_account", "expired", "changed_tab", "edit", "delivery", "nonempty"):
            with self.subTest(unsafe=unsafe):
                self.quantity = int(unsafe == "nonempty")

                def host(frame):
                    reply = self.replacement_observation_host(frame)
                    if frame["operation"] == "get_cart":
                        observation = reply["result"]["observation"]
                        if unsafe == "delivery":
                            observation["snapshot"].update(delivery_count=1, delivery={"display": "I dag, 18:00 - 20:00"})
                        elif unsafe == "edit":
                            observation["new_cart"] = False
                        elif unsafe == "expired":
                            reply["observed_at"] = frame["expires_at"]
                        elif unsafe == "changed_tab":
                            reply["browser_binding"] = self.binding
                        elif unsafe == "wrong_account":
                            reply["result"]["verified_context"]["account_sha256"] = "c" * 64
                    return reply

                self.assertEqual(self.run_reset(request, host)[0], 1)
                self.assertEqual(self.files(), before)
                self.assertEqual(self.inspect_cart(), status)
        self.assertEqual(self.writes, 0)

    def test_legacy_reset_retries_before_and_after_atomic_publication(self):
        self.prepare_legacy_pending_cart()
        for failure in ("owner_link", "before_state", "after_replace"):
            with self.subTest(failure=failure):
                status = self.inspect_cart()
                request = self.reset_request(status)
                before = self.state()
                launch_code = f"""
import stat, sys
sys.path.insert(0, {str(SOURCE)!r})
import core
from clients import dots_session as client
original = core._atomic_json
original_link = client.os.link
original_replace = client.os.replace
original_fsync = client.os.fsync
failure = {failure!r}
renamed_state = False
def link(source, target, **kwargs):
    if failure == 'owner_link' and target.parent.name == '.meal-concierge-dots-targets':
        raise OSError('simulated interruption during owner publication')
    return original_link(source, target, **kwargs)
def replace(source, target):
    global renamed_state
    original_replace(source, target)
    renamed_state = failure == 'after_replace' and target.name == 'state.json'
def fsync(descriptor):
    if renamed_state and stat.S_ISDIR(client.os.fstat(descriptor).st_mode):
        raise OSError('simulated interruption before state directory sync')
    return original_fsync(descriptor)
def interrupted(path, value):
    if failure == 'before_state' and path.name == 'state.json' and 'native_cart_legacy_reset' in value:
        raise OSError('simulated interruption during state publication')
    original(path, value)
client.os.link = link
client.os.replace = replace
client.os.fsync = fsync
core._atomic_json = interrupted
raise SystemExit(client.main())
"""
                code, stopped = self.run_reset(request, launch_code=launch_code)
                self.assertEqual(code, 1, stopped)
                self.assertIn("simulated interruption", stopped["error"])
                if failure != "after_replace":
                    self.assertEqual(self.state(), before)
                    self.assertEqual(self.inspect_cart(), status)
                if failure == "before_state":
                    self.frames.clear()
                    self.assertEqual(self.run_reset({**request, "tab_id": "different-tab"})[0], 1)
                    self.assertEqual(self.call(self.ensure())[0], 1)
                    self.assertEqual(self.frames, [])
                if failure == "after_replace":
                    self.frames.clear()
                    fail_sync = f"""
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session as client
def fail_sync(path):
    raise OSError('cannot confirm state durability')
client.sync_native_record = fail_sync
raise SystemExit(client.main())
"""
                    failed_code, failed_retry = self.run_reset(request, launch_code=fail_sync)
                    self.assertEqual(failed_code, 1, failed_retry)
                    self.assertIn("cannot confirm state durability", failed_retry["error"])
                    code, retry = self.run_reset(request)
                    self.assertEqual(code, 0, retry)
                    self.assertTrue(retry["result"]["idempotent"])
                    self.assertEqual(self.frames, [])
        self.assertEqual(self.writes, 0)

    def test_legacy_reset_detects_missing_intent_or_explicit_write_policy(self):
        prior = self.state()
        request = self.reset_request(self.prepare_legacy_pending_cart())
        self.assertEqual(self.run_reset(request)[0], 0)
        self.frames.clear()
        cart = {"operation": "cart", "action": "get"}
        state_file = self.root / "state" / "state.json"
        saved = self.state()
        state_file.write_text(json.dumps(prior))  # Restore state alone while leaving the durable reset intent.
        code, declined = self.call(self.ensure())
        self.assertEqual(code, 1, declined)
        self.assertIn("legacy reset must be recovered", declined["error"])
        code, declined = self.run_reset(request)
        self.assertEqual(code, 1, declined)
        self.assertIn("archive is missing", declined["error"])
        state_file.write_text(json.dumps({key: value for key, value in saved.items()
                                          if key != "native_cart_writes_enabled"}))
        self.assertEqual(self.call(cart)[0], 1)
        state_file.write_text(json.dumps(saved))
        (self.root / "state" / "native-cart-legacy-reset-intent.json").unlink()
        self.assertEqual(self.call(cart)[0], 1)
        self.assertEqual(self.run_reset(request)[0], 1)
        self.assertEqual(self.frames, [])

    def test_legacy_reset_requires_exact_cart_batch_and_no_unattributed_dispatch_record(self):
        status = self.prepare_legacy_pending_cart(retain_dispatch=True)
        self.assertEqual(status["dispatch_evidence"], "frame_prepared")
        state = self.state()
        state_file = self.root / "state" / "state.json"
        pending = state["pending_cart_change"]
        state_file.write_text(json.dumps({**state, "pending_cart_change": {**pending, "cart_only": True}}))
        self.assertEqual(self.inspect_cart()["dispatch_evidence"], "no_frame_record")
        self.assertNotIn("legacy_reset_digest", self.inspect_cart())
        shutil.rmtree(self.root / "state" / "native-cart-dispatch")
        for changed in ({"operations": [{}]}, {"expected": {}}, {"stopped_before_next_click": True},
                        {"clear_requested": True, "clear_id": "b" * 32}, {"cart_only": 1},
                        {"before": {**pending["before"], "invalid": 1},
                         "expected": {**pending["expected"], "invalid": 1}}):
            with self.subTest(changed=changed):
                state_file.write_text(json.dumps({**state, "pending_cart_change": {**pending, **changed}}))
                self.assertNotIn("legacy_reset_digest", self.inspect_cart())
        self.assertEqual(self.frames, [])

    def test_legacy_reset_reconcile_retry_reports_a_recorded_cart_drift(self):
        request = self.reset_request(self.prepare_legacy_pending_cart())
        self.assertEqual(self.run_reset(request)[0], 0)
        self.binding = {**self.binding, "tab_id": request["tab_id"]}
        self.assertEqual(self.call({"operation": "native_cart_policy", "action": "set", "enabled": True,
                                    "browser_binding": self.binding})[0], 0)

        def drift_after_dispatch(frame):
            result = self.host(frame)
            if frame["operation"] == "manipulate_cart":
                self.quantity += 1  # A later cart change obscures the result of the acknowledged batch.
            return result

        self.assertEqual(self.call(self.ensure(), host=drift_after_dispatch)[0], 1)
        operation_id = self.state()["pending_cart_change"]["operation_id"]
        reconcile = {"operation": "cart", "action": "reconcile_change", "operation_id": operation_id}
        code, first = self.call(reconcile)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["result"]["status"], "needs_input")
        self.assertFalse(first["result"]["reconciled"])
        self.frames.clear()
        code, again = self.call(reconcile)
        self.assertEqual(code, 0, again)
        self.assertEqual(again["result"], {"reconciled": False, "cart_write_pending": False,
                                           "status": "completed_with_cart_drift"})
        self.assertEqual(self.frames, [])
        self.assertEqual(self.writes, 1)

    def test_legacy_reset_refuses_a_new_write_even_if_dispatch_files_are_missing(self):
        def lose_reply(frame):
            return None if frame["effect"] == "cart_write" else self.host(frame)

        self.assertEqual(self.call(self.ensure(), host=lose_reply)[0], 1)
        shutil.rmtree(self.root / "state" / "native-cart-dispatch")
        self.assertEqual(self.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                    "browser_binding": self.binding})[0], 0)
        self.assertEqual(self.state()["native_cart_dispatch_protocol"], 1)
        status = self.inspect_cart()
        self.assertEqual(status["dispatch_evidence"], "no_frame_record")
        self.assertNotIn("legacy_reset_digest", status)

    def host_pre_click_stop(self, frame):
        if frame["effect"] != "cart_write":
            return self.host(frame)
        result = {"dispatched": False, "stopped_before_first_click": True, "no_pending_clicks": True}
        self.assertEqual(frame["stop_before_first_click_result"], result)
        self.assertEqual(frame["operation_id"], self.state()["pending_cart_change"]["operation_id"])
        return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

    def test_native_cart_stop_before_click_preserves_original_quantities_and_receipt(self):
        code, ended = self.call(self.ensure(), host=self.host_pre_click_stop)
        self.assertEqual(code, 0, ended)
        self.assertFalse(ended["result"]["ensured"])
        self.assertEqual(ended["result"]["status"], "not_dispatched")
        self.assertNotIn("pending_cart_change", self.state())
        operation = ended["result"]["operation_id"]
        self.assertEqual(self.state()["cart_change_receipts"][operation]["status"], "not_dispatched")
        self.frames.clear()
        code, known = self.call({"operation": "cart", "action": "reconcile_change", "operation_id": operation})
        self.assertEqual(code, 0, known)
        self.assertEqual(known["result"], {"reconciled": False, "cart_write_pending": False, "status": "not_dispatched"})
        self.assertEqual(self.call({"operation": "cart", "action": "reconcile_change"})[1]["result"],
                         {"reconciled": False, "cart_write_pending": False, "status": "no_pending"})
        self.assertEqual(self.frames, [])
        self.assertEqual((self.quantity, self.writes), (0, 0))

    def test_native_cart_stop_must_be_timely_and_certain(self):
        def late(frame):
            reply = self.host_pre_click_stop(frame)
            if frame["effect"] == "cart_write":
                reply["observed_at"] = frame["expires_at"]
            return reply

        self.assertEqual(self.call(self.ensure(), host=late)[0], 1)
        self.assertEqual(self.inspect_cart()["dispatch_evidence"], "frame_prepared")
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual((self.quantity, self.writes), (0, 0))

    def test_native_cart_stop_durable_before_interruption_reconciles_without_frames(self):
        launch_code = f"""
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session as client
publish = client.publish_native_record
def interrupted(path, record):
    publish(path, record)
    if record.get('outcome') == 'not_dispatched':
        raise OSError('interrupted after the original pre-click ending')
client.publish_native_record = interrupted
raise SystemExit(client.main())
"""
        code, stopped = self.run_session("call", {"request_id": str(uuid.uuid4()), "request": self.ensure()},
                                         self.host_pre_click_stop, launch_code=launch_code)
        self.assertEqual(code, 1, stopped)
        self.assertEqual(self.inspect_cart()["dispatch_evidence"], "host_stopped_before_click")
        operation = self.state()["pending_cart_change"]["operation_id"]
        self.frames.clear()
        code, bad = self.call({"operation": "cart", "action": "reconcile_change", "operation_id": "different"})
        self.assertEqual(code, 1, bad)
        self.assertEqual(self.inspect_cart()["dispatch_evidence"], "host_stopped_before_click")
        fail_sync = f"""
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session as client
def fail(path):
    raise OSError('could not sync original ending')
client.sync_native_record = fail
raise SystemExit(client.main())
"""
        request = {"operation": "cart", "action": "reconcile_change", "operation_id": operation}
        code, unsynced = self.run_session("call", {"request_id": str(uuid.uuid4()), "request": request},
                                         launch_code=fail_sync)
        self.assertEqual(code, 1, unsynced)
        self.assertIn("could not sync original ending", unsynced["error"])
        self.assertIn("pending_cart_change", self.state())
        code, recovered = self.call(request)
        self.assertEqual(code, 0, recovered)
        self.assertEqual(recovered["result"], {"reconciled": False, "cart_write_pending": False,
                                               "status": "not_dispatched"})
        self.assertEqual(self.state()["cart_change_receipts"][operation]["status"], "not_dispatched")
        self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.frames, [])
        self.assertEqual((self.quantity, self.writes), (0, 0))

    def test_native_cart_stop_after_prior_batch_reports_partial_clear(self):
        self.quantity = 3
        code, before = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, before)

        def after_first_batch(frame):
            return self.host_pre_click_stop(frame) if self.writes else self.host(frame)

        code, stopped = self.call({"operation": "cart", "action": "clear", "cart_digest": before["result"]["cart_digest"]},
                                  host=after_first_batch)
        self.assertEqual(code, 0, stopped)
        self.assertFalse(stopped["result"]["cleared"])
        self.assertEqual(stopped["result"]["status"], "partially_applied")
        self.assertEqual(stopped["result"]["batch_status"], "not_dispatched")
        self.assertEqual(stopped["result"]["completed_batches"], 1)
        self.assertEqual((self.quantity, self.writes), (1, 1))

    def test_native_cart_stop_result_lost_after_core_commit_is_recoverable_by_frame_operation(self):
        launch_code = f"""
import sys
sys.path.insert(0, {str(SOURCE)!r})
from clients import dots_session as client
publish = client.dots.exclusive_json
def interrupted(path, record, maximum):
    if path.name == 'result.json':
        raise OSError('interrupted before publishing the command result')
    publish(path, record, maximum)
client.dots.exclusive_json = interrupted
raise SystemExit(client.main())
"""
        original_id = str(uuid.uuid4())
        code, stopped = self.run_session("call", {"request_id": original_id, "request": self.ensure()},
                                         self.host_pre_click_stop, launch_code=launch_code)
        self.assertEqual(code, 1, stopped)
        operation = self.frames[-1]["operation_id"]
        self.assertNotIn("pending_cart_change", self.state())
        self.frames.clear()
        self.assertEqual(self.call(self.ensure(), original_id)[1]["status"], "incomplete")
        code, receipt = self.call({"operation": "cart", "action": "reconcile_change", "operation_id": operation})
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["result"]["status"], "not_dispatched")
        self.assertFalse(receipt["result"]["reconciled"])
        self.assertEqual(self.frames, [])
        self.assertEqual((self.quantity, self.writes), (0, 0))

    def test_native_cart_accept_current_archives_original_removed_test_unit_as_unknown(self):
        reset = self.reset_request(self.prepare_legacy_pending_cart())
        self.assertEqual(self.run_reset(reset)[0], 0)
        legacy_archive = self.state()["native_cart_legacy_reset"]
        self.binding = {**self.binding, "tab_id": reset["tab_id"]}
        policy = {"operation": "native_cart_policy", "action": "set", "browser_binding": self.binding}
        self.assertEqual(self.call({**policy, "enabled": True})[0], 0)
        self.quantity = 1
        code, initial = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, initial)
        original_id = str(uuid.uuid4())
        clear = {"operation": "cart", "action": "clear", "cart_digest": initial["result"]["cart_digest"],
                 "response_view": "agent", "view_offset": 0, "view_limit": 2, "view_section": "items"}

        def stop_with_original_generic_error(frame):
            if frame["effect"] != "cart_write":
                return self.host(frame)
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": datetime.now(timezone.utc).isoformat(), "error": "synthetic readiness failure"}

        code, failed = self.call(clear, original_id, stop_with_original_generic_error)
        self.assertEqual(code, 1, failed)
        self.assertIn("native host operation failed", failed["error"])
        self.assertEqual(self.call({**policy, "enabled": False})[0], 0)
        pending = self.state()["pending_cart_change"]
        self.quantity = 0  # Separate, owner-authorized UI cleanup, outside Meal Concierge.
        code, fresh = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, fresh)
        request = {"operation": "cart", "action": "accept_current", "operation_id": pending["operation_id"],
                   "original_request_id": original_id, "cart_digest": fresh["result"]["cart_digest"],
                   "accept_unknown_dispatch": True, "original_executor_retired": True}

        def observed(frame):
            return self.replacement_observation_host(frame, tab_id=self.binding["tab_id"])

        self.frames.clear()
        self.assertEqual(self.call(request, host=observed)[0], 1)  # Still within the original write window.
        self.assertEqual(self.frames, [])
        frame_path, = (self.root / "state" / "native-cart-dispatch").glob("*/frame.json")
        frame = json.loads(frame_path.read_bytes())
        now = datetime.now(timezone.utc)
        frame.update(emitted_at=(now - timedelta(minutes=2)).isoformat(),
                     expires_at=(now - timedelta(minutes=1)).isoformat())
        frame_path.write_text(json.dumps(frame))  # The later recovery runs after the original frame expired.
        originals = self.files()
        for changed in ({"original_request_id": str(uuid.uuid4())}, {"operation_id": "different"},
                        {"accept_unknown_dispatch": False}, {"original_executor_retired": False}):
            self.assertEqual(self.call({**request, **changed}, host=observed)[0], 1)
            self.assertEqual(self.frames, [])
        self.quantity = 1
        self.assertEqual(self.call(request, host=observed)[0], 1)
        self.assertEqual(self.state()["pending_cart_change"], pending)
        self.quantity = 0
        self.frames.clear()
        request_id = str(uuid.uuid4())
        code, accepted = self.call(request, request_id, observed)
        self.assertEqual(code, 0, accepted)
        self.assertEqual(accepted["result"]["historical_dispatch"], "unknown")
        self.assertEqual([frame["operation"] for frame in self.frames], ["verify_observation_context", "get_cart"])
        self.assertFalse(self.inspect_cart()["writes_enabled"])
        self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.state()["native_cart_legacy_reset"], legacy_archive)
        archived = self.state()["cart_change_receipts"][pending["operation_id"]]
        self.assertEqual(archived["original_operation"], pending)
        self.assertEqual(archived["dispatch_outcome"], "unknown")
        self.assertEqual(archived["native_owner_review"]["frame"], frame)
        for name, contents in originals.items():
            if name != "state/state.json":
                self.assertEqual(self.files()[name], contents, name)
        self.frames.clear()
        self.assertEqual(self.call(clear, original_id), (1, failed))
        self.assertEqual(self.call(request, request_id), (0, accepted))
        code, recovered = self.call({"operation": "cart", "action": "reconcile_change",
                                     "operation_id": pending["operation_id"]})
        self.assertEqual(code, 0, recovered)
        self.assertEqual(recovered["result"], {"status": "owner_accepted_cart", "historical_dispatch": "unknown",
                                              "cart_write_pending": False, "reconciled": False})
        self.assertEqual(self.call({"operation": "cart", "action": "reconcile_change"})[1]["result"],
                         {"reconciled": False, "cart_write_pending": False, "status": "no_pending"})
        self.assertEqual(self.frames, [])
        self.assertEqual(self.writes, 0)

    def test_legacy_reset_refuses_dispatch_evidence_and_an_owned_replacement(self):
        status = self.prepare_legacy_pending_cart(retain_dispatch=True)
        self.assertEqual(status["dispatch_evidence"], "frame_prepared")
        self.assertNotIn("legacy_reset_digest", status)
        saved = self.state()
        attempt, = (self.root / "state" / "native-cart-dispatch").iterdir()
        (attempt / "frame.json").unlink()
        (attempt / "ack.json").write_text("{}")
        self.assertEqual(self.inspect_cart()["dispatch_evidence"], "no_frame_record")
        self.assertNotIn("legacy_reset_digest", self.inspect_cart())
        shutil.rmtree(attempt.parent)
        request = self.reset_request(self.inspect_cart())
        attempt.mkdir(parents=True, mode=0o700)
        (attempt / "ack.json").write_text("{}")
        self.assertEqual(self.run_reset(request)[0], 1)
        shutil.rmtree(attempt.parent)
        state_file = self.root / "state" / "state.json"
        state_file.write_text(json.dumps({**saved, "pending_checkout": {"status": "awaiting_confirmation"}}))
        self.assertEqual(self.run_reset(request)[0], 1)
        state_file.write_text(json.dumps(saved))
        root = self.root
        self.root = root.with_name("other-core")
        try:
            binding = {**self.binding, "tab_id": request["tab_id"], "account_sha256": "c" * 64}
            self.assertEqual(self.run_session("init", {**self.config, "browser_binding": binding})[0], 0)
        finally:
            self.root = root
        code, rejected = self.run_reset(request)
        self.assertEqual(code, 1, rejected)
        self.assertIn("already belongs", rejected["error"])
        self.assertEqual(self.frames, [])
        self.assertEqual(self.state(), saved)

    def test_replacement_observation_rejects_privilege_and_context_drift(self):
        cart = {"operation": "cart", "action": "get"}
        self.assertEqual(self.observe_current(cart)[0], 1)  # An ordinary household uses call.
        self.assertEqual(self.frames, [])
        status = self.prepare_legacy_pending_cart()
        before = self.files()
        for request in (self.ensure(), {"operation": "cart", "action": "accept_current"},
                        {"operation": "cart", "action": "reconcile_change"},
                        {"operation": "orders", "action": "get", "order_id": "123456"},
                        {"operation": "orders", "action": "list", "include_first_receipt": 1}):
            with self.subTest(request=request):
                self.assertEqual(self.observe_current(request)[0], 1)
        self.assertEqual(self.observe_current(cart, tab_id=self.binding["tab_id"])[0], 1)
        self.assertEqual(self.frames, [])

        def wrong_before_read(frame):
            reply = self.replacement_observation_host(frame)
            reply["result"]["account_sha256"] = "c" * 64
            return reply

        code, refused = self.observe_current({"operation": "orders", "action": "list"}, host=wrong_before_read)
        self.assertEqual(code, 1, refused)
        self.assertNotIn("result", refused)
        self.assertEqual([frame["operation"] for frame in self.frames], ["verify_observation_context"])
        for invalid in ("account", "cart", "lifetime", "tab", "context_not_verified", "order_edit", "oversized_total"):
            with self.subTest(invalid=invalid):
                def wrong(frame):
                    reply = self.replacement_observation_host(frame)
                    if frame["operation"] == "verify_observation_context":
                        return reply
                    context = reply["result"]["verified_context"]
                    if invalid in {"account", "cart"}:
                        context["account_sha256" if invalid == "account" else "cart_context_sha256"] = "c" * 64
                    elif invalid == "lifetime":
                        reply["observed_at"] = frame["expires_at"]
                    elif invalid == "tab":
                        reply["browser_binding"] = self.binding
                    elif invalid == "context_not_verified":
                        context["account_verified_before_and_after"] = 1
                    elif invalid == "order_edit":
                        reply["result"]["observation"]["new_cart"] = False
                    else:
                        reply["result"]["observation"]["snapshot"]["total"] = 10**400
                    return reply

                code, output = self.observe_current(cart, host=wrong)
                self.assertEqual(code, 1, output)
                self.assertNotIn("result", output)
                if invalid == "oversized_total":
                    self.assertIn("numbers exceed the supported range", output["error"])
        for invalid in ("another_order", "unclassified_receipt"):
            with self.subTest(invalid=invalid):
                def wrong_detail(frame):
                    reply = self.replacement_observation_host(frame)
                    if frame["operation"] == "get_order":
                        detail = reply["result"]["observation"]
                        if invalid == "another_order":
                            detail["order_number"] = "987654"
                        else:
                            for key in ("source_archived", "order_number_label", "heading_matches_pickup_code",
                                        "item_table_class", "item_disclosure_expanded"):
                                del detail[key]
                    return reply

                code, output = self.observe_current({"operation": "orders", "action": "list", "include_first_receipt": True},
                                                    host=wrong_detail)
                self.assertEqual(code, 1, output)
                self.assertNotIn("result", output)
        self.assertEqual(self.inspect_cart(), status)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.writes, 0)

    def test_replacement_observation_refuses_owned_tab_and_conflicting_checkout_without_frames(self):
        self.prepare_legacy_pending_cart()
        root = self.root
        self.root = root.with_name("other-core")
        try:
            binding = {**self.binding, "tab_id": "synthetic-observation-tab", "account_sha256": "c" * 64}
            code, result = self.run_session("init", {**self.config, "browser_binding": binding})
            self.assertEqual(code, 0, result)
        finally:
            self.root = root
        cart = {"operation": "cart", "action": "get"}
        before = self.files()
        code, owned = self.observe_current(cart)
        self.assertEqual(code, 1, owned)
        self.assertIn("already belongs", owned["error"])
        self.assertEqual(self.files(), before)
        state_file = root / "state/state.json"
        state_file.write_text(json.dumps({**self.state(), "pending_checkout": {"status": "awaiting_confirmation"}}))
        before = self.files()
        code, protected = self.observe_current(cart, tab_id="synthetic-unused-tab")
        self.assertEqual(code, 1, protected)
        self.assertIn("pending ordinary MENY cart", protected["error"])
        self.assertEqual(self.frames, [])
        self.assertEqual(self.files(), before)

    def test_current_receipt_layout_stays_a_read_only_visible_window(self):
        code, listed = self.call({"operation": "orders"}, host=self.current_order_layout_host)
        self.assertEqual(code, 0, listed)
        self.assertEqual(listed["result"]["history_scope"], "rendered_last_six_months")
        self.assertEqual(listed["result"]["orders"][0]["history_scope"], "rendered_last_six_months")
        self.assertEqual(listed["result"]["backend_freshness"], "unverified")
        request = {"operation": "orders", "action": "get", "order_id": "123456"}
        command_id = str(uuid.uuid4())
        code, detail = self.call(request, command_id, self.current_order_layout_host)
        self.assertEqual(code, 0, detail)
        self.assertEqual(detail["result"]["order"]["productQuantityCount"], 40)
        self.assertEqual(detail["result"]["order"]["receipt_layout"], "archived")
        self.assertEqual(detail["result"]["order"]["payment_status"], "unknown")
        self.assertEqual(detail["result"]["observation_scope"], "fresh")
        self.assertEqual(detail["result"]["tracking"]["observed_at"], detail["result"]["observed_at"])
        before = len(self.frames)
        code, cached = self.call(request, command_id, self.current_order_layout_host)
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["result"], {**detail["result"], "observation_scope": "historical"})
        stored = json.loads((self.root / "calls" / command_id / "result.json").read_text())
        self.assertEqual(stored["result"], cached["result"])
        self.assertEqual(len(self.frames), before)
        self.assertEqual(self.writes, 0)

    def canonical_order_layout_host(self, frame):
        reply = self.rendered_orders_host(frame)
        reply["result"].update(source_query_keys=[], account_sha256=self.binding["account_sha256"],
                               order_number_label="Ordrenummer", item_disclosure_expanded=True,
                               status_markers=["Bestillingen kan oppdateres frem til mandag kl. 20:00"],
                               delivery_display="tirsdag 8. des. kl. 08:00 - 12:00",
                               amounts={"Sum varer": "80,00 kr", "Reservert beløp": "125,00 kr"})
        return reply

    def test_canonical_meny_order_is_current_read_only_and_replays_as_historical(self):
        request = {"operation": "orders", "action": "get", "order_id": "123456", "response_view": "agent"}
        command_id = str(uuid.uuid4())
        before = self.state()
        code, result = self.call(request, command_id, self.canonical_order_layout_host)
        self.assertEqual(code, 0, result)
        view = result["result"]
        self.assertEqual(view["observation_scope"], "fresh")
        self.assertEqual(view["order"]["receipt_layout"], "current")
        self.assertEqual(view["order"]["tracking"]["status"], "confirmed")
        self.assertEqual(view["order"]["tracking"]["backend_freshness"], "unverified")
        self.assertEqual(view["order"]["amount_displays"]["Reservert beløp"], "125,00 kr")
        self.assertEqual(view["order"]["payment_status"], "unknown")
        self.assertIsNone(view["order"]["order_total"])
        self.assertEqual(view["order"]["delivery_display"], "tirsdag 8. des. kl. 08:00 - 12:00")
        self.assertEqual(view["order"]["observed_at"], view["order_items"]["observed_at"])
        self.assertNotIn("account_sha256", view["order"])
        code, cached = self.call(request, command_id, self.canonical_order_layout_host)
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["result"], {**view, "observation_scope": "historical"})
        self.assertEqual([frame["operation"] for frame in self.frames], ["get_order"])
        self.assertEqual(self.state(), before)

    def test_canonical_meny_order_rejects_wrong_account_route_label_or_incomplete_items(self):
        request = {"operation": "orders", "action": "get", "order_id": "123456"}
        cases = ({"account_sha256": "f" * 64}, {"order_number": "987654"},
                 {"source_path": "/profil/nettbutikk/bestilling/987654"},
                 {"source_query_keys": ["archived"]}, {"order_number_label": "Bestillingskode"},
                 {"item_rows_complete": False}, {"item_disclosure_expanded": False},
                 {"status_markers": ["Bekreftet", "Bestillingen er kansellert"]})
        for changes in cases:
            with self.subTest(changes=changes):
                def changed(frame):
                    reply = self.canonical_order_layout_host(frame)
                    reply["result"].update(changes)
                    return reply

                code, refused = self.call(request, host=changed)
                self.assertEqual(code, 1, refused)
        self.assertEqual(self.writes, 0)

    def test_canonical_meny_cancellation_needs_a_positive_status_and_preserves_unknown_items(self):
        request = {"operation": "orders", "action": "get", "order_id": "123456", "response_view": "agent"}

        def receipt(frame):
            reply = self.canonical_order_layout_host(frame)
            reply["result"].update(status_markers=markers, source_path="/profil/nettbutikk/bestilling/123456")
            return reply

        for markers in ([], ["Ikke kansellert"], ["Kanseller bestilling"]):
            code, result = self.call(request, host=receipt)
            self.assertEqual(code, 0, result)
            self.assertEqual(result["result"]["order"]["observed_status"], "unknown")
            self.assertIsNone(result["result"]["order"]["cancelled"])

        def confirmation(frame):
            reply = receipt(frame)
            fields = ("item_heading", "item_count", "item_table_count", "item_columns", "item_rows_complete",
                      "products", "item_disclosure_expanded")
            for key in fields:
                del reply["result"][key]
            return reply

        code, missing = self.call(request, host=confirmation)
        self.assertEqual(code, 1, missing)
        markers = ["Bestillingen er kansellert."]
        code, cancelled = self.call(request, host=confirmation)
        self.assertEqual(code, 0, cancelled)
        view = cancelled["result"]
        self.assertTrue(view["order"]["cancelled"])
        self.assertEqual(view["order"]["tracking"]["status"], "cancelled")
        self.assertEqual(view["order"]["payment_status"], "unknown")
        self.assertFalse(view["order_items"]["available"])
        self.assertIsNone(view["order_items"]["total"])

    def native_meny_cancellation_host(self, *, acknowledgement=True, eventual=None, order_reader=None):
        clicked = False
        order_reader = order_reader or self.canonical_order_layout_host

        def host(frame):
            nonlocal clicked
            operation = frame["operation"]
            if operation == "get_order":
                reply = order_reader(frame)
                if clicked and eventual:
                    reply["result"]["status_markers"] = [eventual]
                return reply
            if operation == "review_meny_cancellation":
                self.assertEqual(frame["effect"], "cancellation_review")
                self.assertEqual(frame["arguments"]["order"]["order_number"], "123456")
                result = {"available": True, "authenticated": True, "ordinary_cart": True,
                          "no_payment_pending": True, "account_sha256": self.binding["account_sha256"],
                          "source_path": "/trumf-profil/nettbutikk/bestilling/123456",
                          "order_number": "123456", "order_code": "SYNTHETIC",
                          "preview_control": "Kanseller bestilling", "confirm_control": "Kanseller",
                          "dismiss_control": "Avbryt", "dialog_title": "Sikker på at du vil kansellere bestilling SYNTHETIC?",
                          "unique_visible_enabled_controls": True, "no_additional_terms": True, "dialog_closed": True}
            else:
                self.assertEqual(operation, "confirm_meny_cancellation")
                self.assertEqual(frame["effect"], "order_cancellation")
                self.assertLessEqual((datetime.fromisoformat(frame["expires_at"])
                                      - datetime.fromisoformat(frame["emitted_at"])).total_seconds(), 45)
                state = self.state()
                pending = state["pending_cancellation"]
                self.assertEqual(pending["status"], "clicking")
                self.assertEqual(pending["confirmation_id"], frame["confirmation_id"])
                self.assertEqual(state["native_meny_cancellation_dispatch"]["call_id"], frame["call_id"])
                self.assertEqual(state["native_meny_cancellation_dispatch"]["expires_at"], frame["expires_at"])
                self.assertFalse(clicked)
                clicked = True
                if acknowledgement is None:
                    return None
                result = {"dispatched": acknowledgement} if not isinstance(acknowledgement, dict) else acknowledgement
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

        return host

    def prepare_native_meny_cancellation(self, host, command_id=None):
        request = {"operation": "orders", "action": "cancel_prepare", "order_id": "123456"}
        code, review = self.call(request, command_id, host)
        self.assertEqual(code, 0, review)
        self.assertTrue(review["result"]["confirmation_required"])
        self.assertFalse(review["result"]["dispatch"])
        self.assertEqual([frame["operation"] for frame in self.frames[-2:]], ["get_order", "review_meny_cancellation"])
        return {**request, "action": "cancel_confirm", "confirmation_id": review["result"]["confirmation_id"]}

    def test_native_meny_cancel_reuses_shared_journal_and_replays_only_exact_receipt(self):
        host = self.native_meny_cancellation_host(eventual="Bestillingen er kansellert")
        preview_id = str(uuid.uuid4())
        request = self.prepare_native_meny_cancellation(host, preview_id)
        command_id = str(uuid.uuid4())
        code, result = self.call(request, command_id, host)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["result"]["cancelled"])
        self.assertEqual(result["result"]["evidence_kind"], "host_attested_rendered_ui")
        self.assertEqual(result["result"]["payment_resolution"], {"authorization_release": "unknown", "refund": "unknown"})
        before = len(self.frames)
        code, receipt = self.run_session("receipt", {"request_id": command_id})
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["cancelled"])
        self.assertNotIn("order_id", receipt)
        self.assertNotIn("payment_resolution", receipt)
        self.assertEqual(len(self.frames), before)
        preview_path = self.root / "calls" / preview_id / "result.json"
        confirmation_path = self.root / "calls" / command_id / "result.json"
        preview_result = preview_path.read_bytes()
        confirmation_result = confirmation_path.read_bytes()
        code, preview = self.run_session("receipt", {"request_id": preview_id})
        self.assertEqual((code, preview["status"]), (0, "completed"))
        self.assertNotIn("confirmation_id", preview)
        for path, value, identifier in ((preview_path, confirmation_result, preview_id),
                                        (confirmation_path, preview_result, command_id)):
            original = path.read_bytes()
            path.write_bytes(value)
            code, mixed = self.run_session("receipt", {"request_id": identifier})
            self.assertEqual((code, mixed["status"]), (1, "unavailable"))
            self.assertNotIn("cancelled", mixed)
            path.write_bytes(original)
        stopped = {"ok": True, "result": {"status": "not_dispatched", "cancelled": False}}
        confirmation_path.write_text(json.dumps(stopped))
        code, unmatched = self.run_session("receipt", {"request_id": command_id})
        self.assertEqual((code, unmatched["status"]), (1, "unavailable"))
        self.assertNotIn("recorded_status", unmatched)
        contradictory = json.loads(confirmation_result)
        contradictory["result"]["status"] = "cancellation_outcome_unknown"
        confirmation_path.write_text(json.dumps(contradictory))
        self.assertEqual(self.run_session("receipt", {"request_id": command_id})[1]["status"], "unavailable")
        confirmation_path.write_bytes(confirmation_result)
        self.assertEqual(len(self.frames), before)
        self.assertIsNone(self.state()["pending_cancellation"])
        self.assertEqual(sum(f["effect"] == "order_cancellation" for f in self.frames), 1)
        self.frames.clear()
        for retry_id in (command_id, str(uuid.uuid4())):
            code, replay = self.call(request, retry_id, host)
            self.assertEqual(code, 0, replay)
            self.assertEqual(replay["result"]["observation_scope"], "historical")
            self.assertFalse(replay["result"]["dispatch"])
        for action in ("cancel_confirm", "cancel_reconcile"):
            code, wrong = self.call({**request, "action": action, "order_id": "654321"}, host=host)
            self.assertEqual(code, 1, wrong)
            self.assertIn("different order", str(wrong))
        self.assertEqual(self.frames, [])

    def test_native_meny_cancel_drift_stops_before_final_and_expired_preview_releases(self):
        host = self.native_meny_cancellation_host()
        request = self.prepare_native_meny_cancellation(host)

        def changed(frame):
            reply = host(frame)
            reply["result"]["amounts"]["Reservert beløp"] = "130,00 kr"
            return reply

        code, failure = self.call(request, host=changed)
        self.assertEqual(code, 1, failure)
        self.assertIn("order changed", str(failure))
        self.assertFalse(any(f["effect"] == "order_cancellation" for f in self.frames))
        before = self.state()
        self.assertEqual(before["pending_cancellation"]["status"], "awaiting_confirmation")
        before["pending_cancellation"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(before))
        code, planned = self.call({"operation": "profile", "action": "show"})
        self.assertEqual(code, 0, planned)
        self.assertIsNone(self.state()["pending_cancellation"])

    def test_native_meny_cancel_requires_an_exact_boolean_acknowledgement(self):
        stopped = {"dispatched": False, "stopped_before_final_click": True, "no_pending_clicks": True}
        host = self.native_meny_cancellation_host(acknowledgement=stopped)
        request = self.prepare_native_meny_cancellation(host)
        code, failed = self.call(request, host=host)
        self.assertEqual(code, 1, failed)
        self.assertIn("stopped before the final", str(failed))
        self.assertIsNone(self.state()["pending_cancellation"])
        self.frames.clear()
        code, saved = self.call({**request, "action": "cancel_reconcile"}, host=host)
        self.assertEqual(code, 0, saved)
        self.assertEqual(saved["result"]["status"], "not_dispatched")
        self.assertEqual(saved["result"]["observation_scope"], "historical")
        self.assertEqual(self.frames, [])

        host = self.native_meny_cancellation_host(acknowledgement=1)
        request = self.prepare_native_meny_cancellation(host)
        code, malformed = self.call(request, host=host)
        self.assertEqual(code, 1, malformed)
        self.assertEqual(self.state()["pending_cancellation"]["status"], "uncertain")
        self.assertEqual(sum(f["effect"] == "order_cancellation" for f in self.frames), 1)

    def test_native_meny_cancel_can_resume_after_runner_stops_in_nonfinal_review(self):
        host = self.native_meny_cancellation_host(eventual="Bestillingen er kansellert")
        request = self.prepare_native_meny_cancellation(host)
        command_id = str(uuid.uuid4())

        def interrupted(frame):
            if frame["operation"] == "review_meny_cancellation":
                self.assertEqual(self.state()["pending_cancellation"]["status"], "awaiting_confirmation")
                self.assertNotIn("native_meny_cancellation_dispatch", self.state())
                raise InterruptedError("runner stopped during preview")
            return host(frame)

        with self.assertRaisesRegex(InterruptedError, "stopped during preview"):
            self.call(request, command_id, interrupted)
        self.assertEqual(self.state()["pending_cancellation"]["status"], "awaiting_confirmation")
        self.frames.clear()
        code, replay = self.call(request, command_id, host)
        self.assertEqual(code, 1, replay)
        self.assertEqual(replay["status"], "incomplete")
        self.assertEqual(self.frames, [])
        code, resumed = self.call(request, host=host)
        self.assertEqual(code, 0, resumed)
        self.assertTrue(resumed["result"]["cancelled"])
        self.assertEqual(sum(f["effect"] == "order_cancellation" for f in self.frames), 1)

    def test_native_meny_cancel_lost_ack_recovers_read_only_on_verified_replacement(self):
        host = self.native_meny_cancellation_host(acknowledgement=None)
        request = self.prepare_native_meny_cancellation(host)
        code, failed = self.call(request, host=host)
        self.assertEqual(code, 1, failed)
        self.assertEqual(self.state()["pending_cancellation"]["status"], "uncertain")
        self.assertEqual(sum(f["effect"] == "order_cancellation" for f in self.frames), 1)
        self.frames.clear()
        code, denied = self.call(request, host=host)
        self.assertEqual(code, 1, denied)
        code, unrelated = self.call(self.ensure(), host=host)
        self.assertEqual(code, 1, unrelated)
        self.assertEqual(self.frames, [])
        reconcile = {**request, "action": "cancel_reconcile"}
        observation = {**reconcile, "observation_tab_id": "synthetic-observation-tab", "original_executor_stopped": True}
        for early_request in (reconcile, observation):
            code, early = self.call(early_request, host=host)
            self.assertEqual(code, 1, early)
            self.assertIn("original MENY cancellation permit expires", str(early))
            self.assertEqual(self.frames, [])
        state = self.state()
        state["native_meny_cancellation_dispatch"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(state))
        code, stale = self.call(reconcile, host=self.canonical_order_layout_host)
        self.assertEqual(code, 0, stale)
        self.assertEqual(stale["result"]["status"], "cancellation_outcome_unknown")
        self.assertIsNone(stale["result"]["cancelled"])

        def archived(frame, *, wrong_account=False):
            reply = self.replacement_observation_host(frame)
            if frame["operation"] == "get_order":
                receipt = reply["result"]["observation"]
                account = "f" * 64 if wrong_account else self.binding["account_sha256"]
                receipt.update(account_sha256=account, status_markers=["Kansellert"])
            return reply

        code, foreign = self.call(observation, host=lambda frame: archived(frame, wrong_account=True))
        self.assertEqual(code, 1, foreign)
        self.assertIsNotNone(self.state()["pending_cancellation"])
        code, recovered = self.call(observation, host=archived)
        self.assertEqual(code, 0, recovered)
        self.assertTrue(recovered["result"]["cancelled"])
        self.assertIsNone(self.state()["pending_cancellation"])
        self.assertTrue(all(frame["effect"] == "read" for frame in self.frames))

    def test_native_meny_cancel_reconcile_closes_an_exact_delivered_order(self):
        host = self.native_meny_cancellation_host()
        request = self.prepare_native_meny_cancellation(host)
        code, active = self.call(request, host=host)
        self.assertEqual(code, 0, active)
        self.assertIsNone(active["result"]["cancelled"])
        state = self.state()
        state["native_meny_cancellation_dispatch"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(state))
        self.frames.clear()

        def delivered(frame):
            reply = self.canonical_order_layout_host(frame)
            reply["result"]["status_markers"] = ["Levert"]
            return reply

        code, result = self.call({**request, "action": "cancel_reconcile"}, host=delivered)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["status"], "delivered")
        self.assertIs(result["result"]["cancelled"], False)
        self.assertFalse(result["result"]["retry_allowed"])
        self.assertIsNone(self.state()["pending_cancellation"])
        self.assertEqual([frame["operation"] for frame in self.frames], ["get_order"])

    def cancellation_notice(self, order_id="123456"):
        return {"message": "Bestillingen er kansellert", "source_origin": "https://meny.no",
                "source_path": "/trumf-profil/nettbutikk/bestilling/123456", "source_query_keys": [],
                "source_hash": "", "order_number": order_id,
                "order_number_label": "Ordrenummer", "order_code": "SYNTHETIC",
                "account_sha256": self.binding["account_sha256"], "same_receipt_after_click": True}

    def test_native_meny_cancel_keeps_exact_merchant_message_separate_from_stale_receipt(self):
        host = self.native_meny_cancellation_host(acknowledgement={
            "dispatched": True, "merchant_confirmation": self.cancellation_notice()})
        request = self.prepare_native_meny_cancellation(host)

        def lose_readback(frame):
            if frame["operation"] == "get_order" and any(
                    previous["effect"] == "order_cancellation" for previous in self.frames):
                return None
            return host(frame)

        command_id = str(uuid.uuid4())
        code, reply = self.call(request, command_id, lose_readback)
        self.assertEqual(code, 1, reply)
        state = self.state()
        self.assertEqual(state["pending_cancellation"]["status"], "uncertain")
        notice = state["native_meny_cancellation_dispatch"]["merchant_confirmation"]
        self.assertEqual(reply["merchant_confirmation"], {**notice, "observation_scope": "fresh"})
        self.assertTrue(notice["observed_at"])
        self.assertEqual(notice["message"], "Bestillingen er kansellert")
        historical_notice = {**notice, "observation_scope": "historical"}
        before = len(self.frames)
        code, cached = self.call(request, command_id, lose_readback)
        self.assertEqual(code, 1, cached)
        self.assertEqual(cached["merchant_confirmation"], historical_notice)
        stored = json.loads((self.root / "calls" / command_id / "result.json").read_text())
        self.assertEqual(stored["merchant_confirmation"], historical_notice)
        code, receipt = self.run_session("receipt", {"request_id": command_id})
        self.assertEqual((code, receipt["status"]), (1, "failed"))
        self.assertEqual(receipt["merchant_confirmation"], {
            "message": "Bestillingen er kansellert", "observation_scope": "historical"})
        self.assertNotIn("cancelled", receipt)
        self.assertNotIn("error", receipt)
        result_path = self.root / "calls" / command_id / "result.json"
        original = result_path.read_bytes()
        saved_location = stored["merchant_confirmation"]["source_path"]
        stored["merchant_confirmation"]["source_path"] = saved_location.rsplit("/", 1)[0] + "/222222"
        result_path.write_text(json.dumps(stored))
        self.assertEqual(self.run_session("receipt", {"request_id": command_id})[1]["status"], "unavailable")
        stored["merchant_confirmation"]["source_path"] = saved_location
        stored["merchant_confirmation"]["account_sha256"] = "f" * 64
        result_path.write_text(json.dumps(stored))
        self.assertEqual(self.run_session("receipt", {"request_id": command_id})[1]["status"], "unavailable")
        result_path.write_bytes(original)
        self.assertEqual(len(self.frames), before)
        state["native_meny_cancellation_dispatch"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(state))

        self.frames.clear()
        observation_id = str(uuid.uuid4())
        code, observed = self.call({**request, "action": "cancel_reconcile"}, observation_id, self.canonical_order_layout_host)
        self.assertEqual(code, 0, observed)
        self.assertEqual(observed["result"]["observation_scope"], "fresh")
        self.assertEqual(observed["result"]["merchant_confirmation"], historical_notice)
        self.assertEqual(observed["result"]["tracking"]["status"], "confirmed")
        self.assertIsNone(observed["result"]["cancelled"])
        self.assertFalse(observed["result"]["dispatch"])
        self.assertEqual([frame["operation"] for frame in self.frames], ["get_order"])
        code, ambiguous = self.run_session("receipt", {"request_id": observation_id})
        self.assertEqual((code, ambiguous["recorded_status"]), (0, "cancellation_outcome_unknown"))
        self.assertNotIn("cancelled", ambiguous)
        self.assertEqual(ambiguous["merchant_confirmation"]["observation_scope"], "historical")
        observation_path = self.root / "calls" / observation_id / "result.json"
        wrong = json.loads(observation_path.read_bytes())
        wrong["result"]["tracking"]["order_id"] = "222222"
        observation_path.write_text(json.dumps(wrong))
        self.assertEqual(self.run_session("receipt", {"request_id": observation_id})[1]["status"], "unavailable")
        self.assertEqual([frame["operation"] for frame in self.frames], ["get_order"])

        def cancelled(frame):
            reply = self.canonical_order_layout_host(frame)
            reply["result"]["status_markers"] = ["Bestillingen er kansellert"]
            return reply

        reconcile = {**request, "action": "cancel_reconcile"}
        code, settled = self.call(reconcile, host=cancelled)
        self.assertEqual(code, 0, settled)
        self.assertTrue(settled["result"]["cancelled"])
        state = self.state()
        del state["native_meny_cancellation_dispatch"]  # Another permit can replace this transient record.
        (self.root / "state/state.json").write_text(json.dumps(state))
        self.frames.clear()
        code, historical = self.call(reconcile, host=cancelled)
        self.assertEqual(code, 0, historical)
        self.assertEqual(historical["result"]["observation_scope"], "historical")
        self.assertEqual(historical["result"]["merchant_confirmation"], historical_notice)
        self.assertEqual(self.frames, [])

    def test_native_meny_cancel_rejects_a_merchant_message_for_another_order(self):
        host = self.native_meny_cancellation_host(acknowledgement={
            "dispatched": True, "merchant_confirmation": self.cancellation_notice(order_id="654321")})
        request = self.prepare_native_meny_cancellation(host)
        self.frames.clear()
        code, reply = self.call(request, host=host)
        self.assertEqual(code, 1, reply)
        self.assertIn("dispatch is uncertain", reply["error"])
        self.assertEqual(self.state()["pending_cancellation"]["status"], "uncertain")
        self.assertNotIn("merchant_confirmation", self.state()["native_meny_cancellation_dispatch"])
        self.assertEqual([frame["operation"] for frame in self.frames],
                         ["get_order", "review_meny_cancellation", "confirm_meny_cancellation"])

    def test_native_meny_cancel_rejects_an_archived_path_as_the_immediate_merchant_message(self):
        notice = {**self.cancellation_notice(), "source_query_keys": ["archived", "mworderid"]}
        host = self.native_meny_cancellation_host(acknowledgement={"dispatched": True, "merchant_confirmation": notice})
        request = self.prepare_native_meny_cancellation(host)
        code, reply = self.call(request, host=host)
        self.assertEqual(code, 1, reply)
        self.assertIn("dispatch is uncertain", reply["error"])
        self.assertNotIn("merchant_confirmation", self.state()["native_meny_cancellation_dispatch"])

    def test_rendered_orders_require_a_positive_status_in_older_layouts(self):
        for host in (self.rendered_orders_host, self.current_order_layout_host):
            for marker, expected in (("Ikke kansellert", "unknown"), ("Kansellert bestilling", "cancelled")):
                with self.subTest(layout=host.__name__, marker=marker):
                    def status(frame):
                        reply = host(frame)
                        if frame["operation"] == "get_orders":
                            reply["result"]["orders"][0]["status_marker"] = marker
                        else:
                            reply["result"]["status_markers"] = [marker]
                        return reply

                    code, history = self.call({"operation": "orders"}, host=status)
                    self.assertEqual(code, 0, history)
                    self.assertEqual(history["result"]["orders"][0]["status"], expected)
                    code, detail = self.call({"operation": "orders", "action": "get", "order_id": "123456"}, host=status)
                    self.assertEqual(code, 0, detail)
                    self.assertEqual(detail["result"]["tracking"]["status"], expected)

    def test_current_receipt_layout_rejects_a_different_link_or_closed_disclosure(self):
        cases = (("list", "row", {"same_archived_url": False}), ("list", "row", {"receipt_label": "Endre"}),
                 ("list", "row", {"cell_count": 7}), ("list", "result", {"table_class": "other"}),
                 ("list", "result", {"heading": "Unrelated fixture heading"}),
                 ("get", "result", {"item_disclosure_expanded": False}), ("get", "result", {"source_archived": False}),
                 ("get", "result", {"order_number_label": "Bestillingskode"}),
                 ("get", "result", {"heading": "BESTILLING other", "heading_matches_pickup_code": False}))
        for action, target, changes in cases:
            with self.subTest(action=action, changes=changes):
                def changed(frame):
                    reply = self.current_order_layout_host(frame)
                    result = reply["result"]
                    destination = result["orders"][0] if target == "row" else result
                    destination.update(changes)
                    return reply
                request = {"operation": "orders", "action": action}
                if action == "get":
                    request["order_id"] = "123456"
                code, result = self.call(request, host=changed)
                self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 0)

    def test_native_orders_protected_actions_and_invalid_inputs_stop_before_intent(self):
        before = self.files()
        requests = [{"operation": "orders", "action": action, "order_id": "123456"}
                    for action in ("change_begin", "cancel_submit", "cancel_confirm", "cancel_reconcile", "remove_prepare")]
        requests += [{"operation": "orders", "action": "get", "order_id": identity}
                     for identity in ("", "../123", "synthetic", 123456)]
        requests.append({"operation": "orders", "action": "cancel_prepare", "order_id": "../123"})
        requests += [{"operation": "orders", "limit": limit} for limit in (0, 6, True)]
        for request in requests:
            with self.subTest(request=request):
                code, result = self.call(request, host=self.rendered_orders_host)
                self.assertEqual(code, 1, result)
                self.assertEqual(self.files(), before)
                self.assertEqual(self.frames, [])

    def test_delivery_read_normalizes_labels_dates_and_from_price_without_writes(self):
        code, policy = self.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                 "browser_binding": self.binding})
        self.assertEqual(code, 0, policy)
        before = self.state()
        code, result = self.call({"operation": "delivery", "action": "list",
                                 "dates": ["2026-10-06", "2026-10-07"]}, host=self.delivery_host)
        self.assertEqual(code, 0, result)
        slots = result["result"]["slots"]
        self.assertEqual(len(slots), 1)
        slot = slots[0]
        self.assertEqual(slot["slot_ref"], "meny:2026-10-06T09:00/12:00")
        self.assertEqual(slot["start_at"], "2026-10-06T09:00:00+02:00")
        self.assertEqual(slot["price_ore"], 4900)
        self.assertEqual(slot["price_kind"], "from")
        self.assertFalse(slot["selected"])
        self.assertEqual(result["result"]["price_display"][slot["slot_ref"]], "fra 49 kr")
        self.assertIn("6. oktober", result["result"]["display"][slot["slot_ref"]])
        for key in ("profile", "menu", "pending_cart_change", "cart_plan", "native_cart_writes_enabled"):
            self.assertEqual(before.get(key), self.state().get(key))
        self.assertEqual(self.writes, 0)
        self.assertTrue(all(f["effect"] == "read" for f in self.frames))

    def test_native_delivery_options_use_only_dated_picker_reads(self):
        future = f"{datetime.now(timezone.utc).year + 1}-10-06"
        def picker(frame):
            reply = self.delivery_host(frame)
            if frame["operation"] == "get_delivery_slots":
                row = reply["result"]["slots"][0]
                row["date"] = future
                held = {**row, "date": future[:-2]+"07", "selected": True}
                held["slot_id"] = held["display"] = row["display"].replace("6. oktober", "7. oktober")
                reply["result"]["slots"].append(held)
            return reply

        code, result = self.call({"operation": "delivery", "action": "options", "dates": [future]}, host=picker)
        self.assertEqual(code, 0, result)
        view = result["result"]
        self.assertEqual(view["checked_dates"], [future])
        self.assertNotEqual(view["current_selected"]["slot_ref"], view["options"][0]["slot_ref"])
        self.assertIn(future[:-2]+"07", view["current_selected"]["slot_ref"])
        self.assertEqual(view["options"][0]["price_kind"], "from")
        self.assertEqual(view["options"][0]["reasons"], ["earliest_observed"])
        self.assertFalse(view["selection_changed"])
        self.assertEqual(self.writes, 0)
        self.assertTrue(all(f["effect"] == "read" for f in self.frames))

    def test_delivery_empty_requested_date_requires_a_complete_nonempty_picker(self):
        code, result = self.call({"operation": "delivery", "dates": ["2026-10-07"]}, host=self.delivery_host)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["slots"], [])
        self.assertEqual(result["result"]["display"], {})
        def empty(frame):
            reply = self.delivery_host(frame)
            if frame["operation"] == "get_delivery_slots":
                reply["result"]["slots"] = []
            return reply
        code, result = self.call({"operation": "delivery"}, host=empty)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 0)

    def test_delivery_longer_read_window_rejects_stale_or_future_observations(self):
        for invalid in ("stale", "future"):
            with self.subTest(observation=invalid):
                def changed(frame):
                    reply = self.delivery_host(frame)
                    if frame["operation"] == "get_delivery_slots":
                        boundary = frame["emitted_at"] if invalid == "stale" else frame["expires_at"]
                        offset = -1 if invalid == "stale" else 1
                        reply["observed_at"] = (datetime.fromisoformat(boundary)
                                                + timedelta(seconds=offset)).isoformat()
                    return reply
                code, result = self.call({"operation": "delivery"}, host=changed)
                self.assertEqual(code, 1, result)
                self.assertIn("reply identity or lifetime changed", result["error"])
                self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 0)

    def test_delivery_rejects_changed_route_auth_picker_or_binding(self):
        for field, value in (("source_url", "https://meny.no/trumf-profil"),
                             ("authenticated", False), ("ready", False),
                             ("dialog_count", True), ("dialog_count", 2)):
            with self.subTest(field=field, value=value):
                def changed(frame):
                    reply = self.delivery_host(frame)
                    if frame["operation"] == "get_delivery_slots":
                        reply["result"][field] = value
                    return reply
                code, result = self.call({"operation": "delivery"}, host=changed)
                self.assertEqual(code, 1, result)
        def wrong_binding(frame):
            reply = self.delivery_host(frame)
            if frame["operation"] == "get_delivery_slots":
                reply["browser_binding"] = {**self.binding, "account_sha256": "c" * 64}
            return reply
        code, result = self.call({"operation": "delivery"}, host=wrong_binding)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 0)

    def test_delivery_rejects_conflicting_slot_facts_or_duplicate_refs(self):
        for change in ("date", "label", "duplicate", "selected"):
            with self.subTest(change=change):
                def changed(frame):
                    reply = self.delivery_host(frame)
                    if frame["operation"] == "get_delivery_slots":
                        slots = reply["result"]["slots"]
                        if change == "date":
                            slots[0]["date"] = "2026-10-07"
                        elif change == "label":
                            slots[0]["display"] = slots[0]["display"].replace("09:00", "10:00")
                        elif change == "selected":
                            slots[0]["selected"] = 1
                        else:
                            slots.append(dict(slots[0]))
                    return reply
                code, result = self.call({"operation": "delivery"}, host=changed)
                self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 0)

    def test_delivery_selection_and_address_override_stop_before_intent(self):
        for request in ({"operation": "delivery", "action": "select", "slot_ref": "anything"},
                        {"operation": "delivery", "action": "list", "address_id": "another"},
                        {"operation": "orders", "action": "change_begin", "order_id": "123456"}):
            before = self.files()
            frame_count = len(self.frames)
            code, result = self.call(request)
            self.assertEqual(code, 1, result)
            self.assertEqual(self.files(), before)
            self.assertEqual(len(self.frames), frame_count)

    def test_rebind_retired_browser_preserves_household_and_blocks_old_target(self):
        tab = "synthetic-observation-tab"
        before = self.state()
        request = {"tab_id": tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True}

        def wrong_account(frame):
            reply = self.replacement_observation_host(frame)
            reply["result"]["account_sha256"] = "f" * 64
            return reply

        code, rejected = self.run_session("rebind-tab", request, wrong_account)
        self.assertEqual(code, 1, rejected)
        self.assertEqual(self.state(), before)
        code, rebound = self.run_session("rebind-tab", request, self.replacement_observation_host)
        self.assertEqual(code, 0, rebound)
        self.assertEqual(rebound["result"]["status"], "browser_rebound")
        self.assertFalse(rebound["result"]["writes_enabled"])
        after = self.state()
        self.assertEqual(after["native_tab_rebind"]["previous_tab"], self.binding["tab_id"])
        self.assertEqual(after["profile"], before["profile"])
        self.assertNotEqual(after["product_selection_generation"], before.get("product_selection_generation"))
        self.assertNotEqual(after["native_config_sha256"], before["native_config_sha256"])
        self.binding = {**self.binding, "tab_id": tab}
        read = {"operation": "cart", "action": "get"}
        identifier = str(uuid.uuid4())
        code, result = self.call(read, identifier)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.frames[-1]["browser_binding"]["tab_id"], tab)
        next_tab = "synthetic-third-tab"
        code, latest = self.run_session("rebind-tab", {**request, "tab_id": next_tab, "previous_tab_id": tab},
                                        lambda frame: self.replacement_observation_host(frame, tab_id=next_tab))
        self.assertEqual(code, 0, latest)
        code, saved_read = self.run_session("receipt", {"request_id": identifier})
        self.assertEqual(code, 0, saved_read)
        self.assertEqual(saved_read["status"], "completed")
        self.assertEqual(saved_read["operation"], "cart")
        self.assertEqual(self.call(read, identifier), (0, result))
        code, history = self.run_session("rebind-tab", request)
        self.assertEqual(code, 0, history)
        self.assertEqual(history["result"]["observation_scope"], "historical")
        code, rejected = self.run_session("rebind-tab", {**request, "previous_tab_id": next_tab})
        self.assertEqual(code, 1, rejected)
        self.assertEqual(self.state()["native_tab_rebind"]["tab_id"], next_tab)

    def test_legacy_rebind_retires_earlier_product_approval_before_any_write(self):
        old_apply = {**self.managed_request(), "product_plan_ref": self.prepared_ref}
        tab = "synthetic-observation-tab"
        request = {"tab_id": tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True}
        code, redone = self.run_session("rebind-tab", request, self.replacement_observation_host)
        self.assertEqual(code, 0, redone)
        legacy = self.state()
        legacy["native_tab_rebind"].pop("request_sha256")
        old_generation = legacy["product_selection_generation"] = "a" * 32
        (self.root / "state/state.json").write_text(json.dumps(legacy))
        self.binding = {**self.binding, "tab_id": tab}
        code, enabled = self.call({"operation": "native_cart_policy", "action": "set", "enabled": True,
                                   "browser_binding": self.binding})
        self.assertEqual(code, 0, enabled)
        frames = len(self.frames)
        code, blocked = self.call(old_apply)
        self.assertEqual(code, 1, blocked)
        self.assertIn("new MENY product plan", blocked["error"])
        self.assertEqual(len(self.frames), frames)
        self.assertEqual(self.writes, 0)
        self.assertNotEqual(self.state()["product_selection_generation"], old_generation)

    def protected_delivery_host(self, *, lose_reply=False, altered_address=False):
        from meny import MENY_MONTH_NAMES, MENY_WEEKDAY_NAMES

        tomorrow = datetime.now(ZoneInfo("Europe/Oslo")).date() + timedelta(days=1)
        slot_ref = f"meny:{tomorrow}T09:00/12:00"
        day = f"{tomorrow.day}. {MENY_MONTH_NAMES[tomorrow.month - 1]}"
        window = f"{MENY_WEEKDAY_NAMES[tomorrow.weekday()]} {day} kl. 09:00-12:00"
        price_label = f"fra 49,00 kr fra 49,00 kroner, {day} klokka 09:00 til 12:00"
        state = {"selected": False, "writes": 0}

        def host(frame):
            operation, effect = frame["operation"], frame["effect"]
            if operation == "get_delivery_slots":
                result = {"authenticated": True, "ready": True, "source_url": "https://meny.no/varer",
                          "dialog_count": 1, "slots": [{"slot_id": price_label, "display": price_label,
                              "date": str(tomorrow), "start": "09:00", "end": "12:00", "selected": state["selected"]}]}
                if state.get("empty_calendar"):
                    result["slots"] = []
                    if state.get("empty_calendar") == "verified":
                        result["no_selectable_windows"] = True
            elif operation == "delivery_context":
                result = {"source_url": "https://meny.no/varer", "authenticated": True, "ordinary_cart": True,
                          "home_delivery": True, "address_sha256": ("d" if state.get("changed") and altered_address else "c") * 64,
                          "delivery": window if state["selected"] else None}
            elif operation == "get_cart":
                result = self.snapshot()
                if state["selected"] and self.quantity:
                    result.update(delivery_count=1, delivery={"display": window})
            elif operation == "select_delivery_window":
                self.assertEqual(effect, "delivery_selection")
                pending = self.state()["native_delivery_selection"]
                self.assertEqual(pending["status"], "dispatching")
                self.assertEqual(pending["call_id"], frame["call_id"])
                self.assertEqual(pending["review_digest"], frame["review_digest"])
                self.assertEqual(frame["arguments"]["calendar_label"], price_label)
                state.update(selected=True, writes=state["writes"] + 1)
                if lose_reply:
                    return None
                result = {"dispatched": True}
            elif operation == "review_checkout":
                self.assertEqual(effect, "checkout_review")
                lifetime = datetime.fromisoformat(frame["expires_at"]) - datetime.fromisoformat(frame["emitted_at"])
                self.assertGreater(lifetime, timedelta(seconds=60))
                self.assertLessEqual(lifetime, timedelta(seconds=120))
                result = {"ordinary_cart": True, "url": "https://meny.no/kassen", "address_sha256": "c" * 64,
                          "items": {PRODUCT: 1}, "payment": {"ready": True, "authenticated": True, "vipps_checked": True,
                              "home_delivery": True, "submit_enabled": True, "submit_controls": 1, "total": 69.0,
                              "delivery": window, "price_rows": [False, [["product_subtotal", 2000],
                                  ["delivery_price", 4900], ["reserved_total", 6900]]]}}
            elif operation == "verify_observation_context":
                result = {**{key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")},
                          "authenticated": True, "new_cart": True}
            else:
                return self.host(frame)
            observed = datetime.now(timezone.utc).isoformat()
            if operation == "review_checkout":
                state["review_observed_at"] = observed
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": observed, "result": result}

        return slot_ref, state, host

    def test_reviewed_delivery_selection_and_vipps_handoff(self):
        self.quantity = 1
        reference, live, host = self.protected_delivery_host()
        code, prepared = self.call({"operation": "delivery", "action": "prepare", "slot_ref": reference}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        self.assertEqual(review["status"], "delivery_review")
        self.assertFalse(review["dispatch"])
        self.assertEqual(live["writes"], 0)
        select_review = {"operation": "delivery", "action": "select",
                         "reservation_approved": True,
                         **{key: review[key] for key in ("review_id", "review_digest")}}
        code, selected = self.call(select_review, host=host)
        self.assertEqual(code, 0, selected)
        self.assertEqual(selected["result"]["status"], "delivery_selection_observed")
        self.assertEqual(selected["result"]["backend_freshness"], "unverified")
        self.assertEqual(live["writes"], 1)
        code, repeated = self.call(select_review, host=host)
        self.assertEqual(code, 1, repeated)
        code, ready = self.call({"operation": "checkout", "action": "prepare"}, host=host)
        self.assertEqual(code, 0, ready)
        self.assertEqual(ready["result"]["status"], "owner_checkout_ready")
        self.assertEqual(ready["result"]["checkout_total_ore"], 6900)
        self.assertEqual(ready["result"]["observed_at"], live["review_observed_at"])
        self.assertFalse(ready["result"]["dispatch"])
        self.assertEqual(live["writes"], 1)

    def native_payment_reply(self, frame, result):
        return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                "observed_at": datetime.now(timezone.utc).isoformat(), "result": result}

    def native_checkout_host(self):
        self.quantity = 1
        slot_ref, selected, ordinary = self.protected_delivery_host()
        selected["selected"] = True
        live = {"merchant_clicks": 0, "phone_clicks": 0, "lose_merchant": False, "lose_phone": False,
                "reprice": False, "wrong_gateway": False, "phase": "vipps_form", "order_id": "123457",
                "history": ["123456"], "receipt_order": None, "form_sha256": "e" * 64}

        def host(frame):
            op = frame["operation"]
            if live.get("expired_hold_cleared") and op in {"get_cart", "delivery_context"}:
                result = ordinary(frame)["result"]
                result["delivery"] = None
                if op == "get_cart":
                    result["delivery_count"] = 0
            elif op == "review_meny_checkout":
                result = ordinary({**frame, "operation": "review_checkout"})["result"]
                result.update(authenticated=True, account_sha256=self.binding["account_sha256"],
                              hold_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat(),
                              submit_label="Til betaling", item_lines=[{"identity": "Synthetic oats", "product_id": PRODUCT,
                                                                        "quantity": 1, "unit_price_ore": 2000}])
                live["display"] = result["payment"]["delivery"]
                if live["reprice"]:
                    rows = result["payment"]["price_rows"][1]
                    rows[1:2] = [["delivery_price", 4000], ["picking_fee", 900]]
            elif op == "read_meny_checkout_history":
                self.assertEqual(frame["arguments"], {"page": 1, "limit": 1000})
                result = {"source_origin": "https://meny.no", "source_path": "/trumf-profil/nettbutikk",
                          "authenticated": True, "account_sha256": self.binding["account_sha256"], "ready": True,
                          "order_ids": live["history"], "empty_verified": not live["history"],
                          "page": 1, "newest_first": True, "unfiltered": True, "rows_complete": live.get("rows_complete", True),
                          "rendered_row_count": len(live["history"])}
            elif op == "submit_meny_checkout":
                self.assertEqual(frame["effect"], "merchant_submission")
                pending = self.state()
                record = pending["native_meny_checkout"]
                self.assertEqual(record["merchant"]["call_id"], frame["call_id"])
                self.assertEqual(pending["pending_checkout"]["native_meny_payment"], record["checkout_id"])
                self.assertEqual(frame["arguments"]["quote"]["reservation_ore"], 6900)
                live["merchant_clicks"] += 1
                if live["lose_merchant"]:
                    return None
                result = {"dispatched": True}
            elif op == "observe_meny_vipps_form":
                result = {"origin": "https://api.vipps.no",
                          "path": "/dwo-api-application/v1/deeplink/vippsgateway", "location_sha256": live["form_sha256"],
                          "merchant_call_id": frame["arguments"]["merchant_call_id"],
                          "official_url_verified": True, "direct_transition": True, "merchant": "MENY", "currency": "NOK",
                          "amounts_ore": [4900 if live["wrong_gateway"] else 6900], "recipient_verified": True,
                          "remember_selected": False, "request_sent": False,
                          "control": {"label": "Continue to pay with Vipps", "enabled": True, "count": 1}}
            elif op == "send_meny_vipps_request":
                self.assertEqual(frame["effect"], "vipps_phone_request")
                pending = self.state()["native_meny_checkout"]["phone"]
                self.assertEqual(pending["call_id"], frame["call_id"])
                self.assertEqual(pending["location_sha256"], frame["arguments"]["location_sha256"])
                live["phone_clicks"] += 1
                live["phase"] = "vipps_waiting"
                if live["lose_phone"]:
                    return None
                result = {"dispatched": True}
            elif op == "observe_meny_payment_outcome":
                if live["phase"] == "shop_readback":
                    result = {"status": "shop_readback", "origin": "https://meny.no", "path": "/varer",
                              "account_sha256": self.binding["account_sha256"], "authenticated": True,
                              "order_id": None, "confirmation_visible": False, "no_payment_pending": live.get("closed", True)}
                elif live["phase"] == "merchant_confirmed":
                    result = {"status": live["phase"], "origin": "https://meny.no", "path": "/kassen/bekreftelse",
                              "account_sha256": self.binding["account_sha256"], "authenticated": True,
                              "order_id": live["order_id"], "confirmation_visible": True, "no_payment_pending": True,
                              "original_return_observed": True, "merchant_call_id": frame["arguments"]["merchant_call_id"]}
                else:
                    result = {"status": live["phase"], "origin": "https://api.vipps.no",
                              "path": "/dwo-api-application/v1/deeplink/vippsgateway", "location_sha256": "e" * 64,
                              "amount_ore": 6900, "recipient_verified": True,
                              "merchant_call_id": frame["arguments"]["merchant_call_id"]}
                    if live["phase"] == "vipps_form" and "direct_transition" in live:
                        result["direct_transition"] = live["direct_transition"]
            elif op == "read_meny_checkout_receipt":
                order_id = live["receipt_order"] or live["order_id"]
                result = {"url": f"https://meny.no/profil/nettbutikk/bestilling/{order_id}", "order_id": order_id,
                          "authenticated": True, "account_sha256": self.binding["account_sha256"], "status": "editable",
                          "address_sha256": "c" * 64, "slot_ref": slot_ref, "delivery_display": live["display"],
                          "reservation_ore": 6900, "items_complete": True, "item_count": 1,
                          "items": [{"identity": "Synthetic oats", "quantity": 1}]}
                if live.get("delivered"):
                    result = {key: result[key] for key in ("url", "order_id", "authenticated", "account_sha256")}
                    result.update(status="delivered", no_payment_pending=live.get("no_payment_pending", True))
            else:
                return ordinary(frame)
            return self.native_payment_reply(frame, result)

        return live, host

    def test_native_receipt_distinguishes_missing_incomplete_and_corrupt_without_writing(self):
        from clients import dots

        identifier = str(uuid.uuid4())
        query = {"request_id": identifier}
        run = self.root / "calls" / identifier
        registry = self.home / ".meal-concierge-dots-targets"
        owners = {p: p.read_bytes() for p in registry.iterdir()}
        frames = list(self.frames)
        before = self.files()
        code, missing = self.run_session("receipt", query)
        self.assertEqual((code, missing), (1, {"kind": "core_result", "ok": False,
                                               "request_id": identifier, "status": "not_found"}))
        self.assertEqual(self.files(), before)
        self.assertFalse(run.exists())
        run.mkdir(mode=0o700)
        inaccessible = f"""
from pathlib import Path
import runpy
original = Path.lstat
def lstat(path):
    if path == Path({str(run)!r}):
        raise PermissionError('SYNTHETIC PRIVATE SENTINEL')
    return original(path)
Path.lstat = lstat
runpy.run_path({str(SOURCE / 'clients/dots_session.py')!r}, run_name='__main__')
"""
        code, denied = self.run_session("receipt", query, launch_code=inaccessible)
        self.assertEqual((code, denied["status"]), (1, "unavailable"))
        self.assertNotIn("SYNTHETIC PRIVATE SENTINEL", json.dumps(denied))
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "incomplete")
        config = self.state()["native_config_sha256"]
        intent = run / "intent.json"
        request = {"operation": "checkout", "action": "submit_native"}
        intent_data = dots.encoded({"config_sha256": config, "input": {**query, "request": request}})
        intent.write_bytes(intent_data)
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "incomplete")
        intent.write_bytes(intent_data + b"\n")
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "unavailable")
        intent.write_bytes(intent_data)
        ending = run / "result.json"
        ending.write_text("{\"ok\":true,\"result\":[]}")
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "unavailable")
        ending.unlink()
        ending.symlink_to(intent)
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "unavailable")
        ending.unlink()
        intent.write_text(intent.read_text().replace(config, "f" * 64))
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "unavailable")
        noncanonical = {"request_id": "AAAAAAAA-1111-4111-8111-111111111111"}
        self.assertIn("canonical UUID", self.run_session("receipt", noncanonical)[1]["error"])
        lock = self.root / "command.lock"
        lock.chmod(0o400)
        self.assertEqual(self.run_session("receipt", {"request_id": str(uuid.uuid4())})[1]["status"], "not_found")
        with lock.open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
            blocked = self.run_session("receipt", query)[1]
            self.assertEqual(blocked["status"], "unavailable")
            self.assertNotIn(str(lock), json.dumps(blocked))
        lock.unlink()
        self.assertEqual(self.run_session("receipt", query)[1]["status"], "unavailable")
        self.assertFalse(lock.exists())
        self.assertEqual({p: p.read_bytes() for p in registry.iterdir()}, owners)
        self.assertEqual(self.frames, frames)

    def test_native_receipt_shows_only_the_evidence_stored_for_an_exact_payment_command(self):
        prepare = {"operation": "checkout", "action": "prepare_native"}
        empty_id = str(uuid.uuid4())
        self.assertEqual(self.call(prepare, empty_id)[0], 0)
        _, empty = self.run_session("receipt", {"request_id": empty_id})
        self.assertEqual(empty["recorded_status"], "checkout_cart_empty")
        self.assertNotIn("merchant_dispatch", empty)
        self.assertNotIn("vipps_dispatch", empty)
        live, host = self.native_checkout_host()
        code, prepared = self.call(prepare, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        submit = {"operation": "checkout", "action": "submit_native", "checkout_id": review["checkout_id"],
                  "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        live["reprice"] = True
        failed_id = str(uuid.uuid4())
        self.assertEqual(self.call(submit, failed_id, host=host)[0], 1)
        live["reprice"] = False
        submit_id = str(uuid.uuid4())
        self.assertEqual(self.call(submit, submit_id, host=host)[0], 0)
        frames = list(self.frames)
        before = self.files()
        code, stored = self.run_session("receipt", {"request_id": submit_id})
        self.assertEqual((code, stored), (0, {"kind": "core_result", "ok": True,
                                             "request_id": submit_id, "status": "completed",
                                             "operation": "checkout", "action": "submit_native",
                                             "observation_scope": "historical", "recorded_status": "checkout_pending",
                                             "merchant_dispatch": {"status": "click_acknowledged", "reviewed_control": "Til betaling"},
                                             "vipps_dispatch": {"status": "no_permit_recorded"},
                                             "vipps_request_observed": False}))
        code, failed = self.run_session("receipt", {"request_id": failed_id})
        self.assertEqual((code, failed), (1, {"kind": "core_result", "ok": False,
                                             "request_id": failed_id, "status": "failed",
                                             "operation": "checkout", "action": "submit_native",
                                             "observation_scope": "historical"}))
        _, preparation = self.run_session("receipt", {"request_id": review["checkout_id"]})
        self.assertEqual(preparation["recorded_status"], "checkout_review")
        stages = ("merchant_dispatch", "vipps_dispatch", "vipps_request_observed")
        for stage in stages:
            self.assertNotIn(stage, preparation)
        self.assertEqual(live["merchant_clicks"], 1)
        self.assertEqual(live["phone_clicks"], 0)
        self.assertEqual(self.frames, frames)
        self.assertEqual(self.files(), before)

        result_path = self.root / "calls" / submit_id / "result.json"
        original_result = result_path.read_bytes()
        preparation_path = self.root / "calls" / review["checkout_id"] / "result.json"
        original_preparation = preparation_path.read_bytes()
        preparation_path.write_bytes(original_result)
        code, rejected = self.run_session("receipt", {"request_id": review["checkout_id"]})
        self.assertEqual((code, rejected["status"]), (1, "unavailable"))
        self.assertNotIn("merchant_dispatch", rejected)
        result_path.write_bytes(original_preparation)
        code, rejected = self.run_session("receipt", {"request_id": submit_id})
        self.assertEqual((code, rejected["status"]), (1, "unavailable"))
        self.assertNotIn("merchant_dispatch", rejected)
        mismatched = json.loads(original_result)
        mismatched["result"]["checkout_id"] = empty_id
        result_path.write_text(json.dumps(mismatched))
        code, rejected = self.run_session("receipt", {"request_id": submit_id})
        self.assertEqual((code, rejected["status"]), (1, "unavailable"))
        self.assertNotIn("merchant_dispatch", rejected)
        self.assertNotIn(empty_id, json.dumps(rejected))
        legacy = json.loads(original_result)
        for stage in stages:
            del legacy["result"][stage]
        result_path.write_text(json.dumps(legacy))
        code, unreported = self.run_session("receipt", {"request_id": submit_id})
        self.assertEqual((code, unreported["recorded_status"]), (0, "checkout_pending"))
        self.assertNotIn("merchant_dispatch", unreported)
        for field, value in (("checkout_id", None), ("merchant_dispatch", {"status": "synthetic_unknown"})):
            invalid = json.loads(original_result)
            if value is None:
                del invalid["result"][field]
            else:
                invalid["result"][field] = value
            result_path.write_text(json.dumps(invalid))
            code, rejected = self.run_session("receipt", {"request_id": submit_id})
            self.assertEqual((code, rejected["status"]), (1, "unavailable"))
            self.assertNotIn("merchant_dispatch", rejected)
        self.assertEqual(self.frames, frames)

    def test_native_meny_checkout_fences_lost_clicks_and_reads_the_exact_original(self):
        live, host = self.native_checkout_host()
        code, prepared = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        self.assertEqual(review["merchant_dispatch"], {"status": "no_permit_recorded"})
        self.assertEqual(review["vipps_dispatch"], {"status": "no_permit_recorded"})
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"],
                  "approved_reservation_ore": 6900}
        live["reprice"] = True
        code, stale = self.call(submit, host=host)
        self.assertEqual(code, 1, stale)
        self.assertEqual(live["merchant_clicks"], 0)
        live.update(reprice=False, lose_merchant=True)
        dispatch_id = str(uuid.uuid4())
        code, original = self.call(submit, dispatch_id, host=host)
        self.assertEqual(code, 1, original)
        before = len(self.frames)
        self.assertEqual(self.call(submit, dispatch_id, host=host), (1, original))
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(self.call({"operation": "cart", "action": "get"}, host=host)[0], 1)
        self.assertEqual(len(self.frames), before)
        self.assertEqual(live["merchant_clicks"], 1)

        phone = {**ref, "action": "request_vipps"}
        reconcile = {**ref, "action": "reconcile_native"}
        self.assertEqual(self.call(reconcile, host=host)[0], 0)
        live["form_sha256"] = "f" * 64
        self.assertEqual(self.call(phone, host=host)[0], 1)
        live["form_sha256"] = "e" * 64
        live["wrong_gateway"] = True
        self.assertEqual(self.call(phone, host=host)[0], 1)
        self.assertEqual(live["phone_clicks"], 0)
        live.update(wrong_gateway=False, lose_phone=True)
        self.assertEqual(self.call(phone, host=host)[0], 1)
        self.assertEqual(self.call(phone, host=host)[0], 1)
        self.assertEqual(live["phone_clicks"], 1)
        code, waiting = self.call(reconcile, host=host)
        self.assertEqual(code, 0, waiting)
        self.assertTrue(waiting["result"]["vipps_request_observed"])
        self.assertFalse(waiting["result"]["vipps_click_acknowledged"])
        self.assertEqual(waiting["result"]["merchant_dispatch"],
                         {"status": "outcome_unknown", "reviewed_control": "Til betaling"})
        self.assertEqual(waiting["result"]["vipps_dispatch"],
                         {"status": "outcome_unknown", "reviewed_control": "Continue to pay with Vipps"})
        live.update(phase="merchant_confirmed", order_id="123456")
        self.assertEqual(self.call(reconcile, host=host)[0], 1)
        self.assertNotIn("order_id", self.state()["native_meny_checkout"])
        live.update(order_id="123457", receipt_order="123458")
        self.assertEqual(self.call(reconcile, host=host)[0], 1)
        self.assertEqual(self.state()["native_meny_checkout"]["order_id"], "123457")
        live["receipt_order"] = None
        code, confirmed = self.call(reconcile, host=host)
        self.assertEqual(code, 0, confirmed)
        self.assertEqual(confirmed["result"]["status"], "checkout_confirmed")
        self.assertFalse(confirmed["result"]["dispatch"])
        self.assertIsNone(self.state()["pending_checkout"])
        before = len(self.frames)
        code, historical = self.call(reconcile, host=host)
        self.assertEqual(code, 0, historical)
        self.assertEqual(historical["result"]["observation_scope"], "historical")
        for stage in ("merchant_dispatch", "vipps_dispatch"):
            self.assertEqual(historical["result"][stage], waiting["result"][stage])
        self.assertEqual(len(self.frames), before)

    def test_native_meny_checkout_owner_can_finish_original_form_after_phone_stop(self):
        live, ordinary = self.native_checkout_host()
        code, prepared = self.call({"operation": "checkout", "action": "prepare_native"}, host=ordinary)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"],
                  "approved_reservation_ore": 6900}
        self.assertEqual(self.call(submit, host=ordinary)[0], 0)

        def stop_phone(frame):
            if frame["operation"] == "send_meny_vipps_request":
                return self.native_payment_reply(frame, frame["stop_before_first_click_result"])
            return ordinary(frame)

        phone = {**ref, "action": "request_vipps"}
        code, stopped = self.call(phone, host=stop_phone)
        self.assertEqual(code, 0, stopped)
        self.assertFalse(stopped["result"]["vipps_click_acknowledged"])
        state = self.state()
        self.assertEqual(state["pending_checkout"]["native_meny_payment"], ref["checkout_id"])
        self.assertEqual(state["native_meny_checkout"]["phone"]["ending"], "not_dispatched")
        before = list(self.frames)
        self.assertEqual(self.call(submit, host=ordinary)[0], 1)
        self.assertEqual(self.call(phone, host=ordinary)[0], 1)
        self.assertEqual(self.frames, before)

        live["phase"] = "merchant_confirmed"
        code, confirmed = self.call({**ref, "action": "reconcile_native"}, host=ordinary)
        self.assertEqual(code, 0, confirmed)
        self.assertEqual(confirmed["result"]["status"], "checkout_confirmed")
        self.assertFalse(confirmed["result"]["vipps_click_acknowledged"])
        self.assertEqual(confirmed["result"]["merchant_dispatch"],
                         {"status": "click_acknowledged", "reviewed_control": "Til betaling"})
        self.assertEqual(confirmed["result"]["vipps_dispatch"],
                         {"status": "stopped_before_click", "reviewed_control": "Continue to pay with Vipps"})
        self.assertEqual([frame["operation"] for frame in self.frames[len(before):]],
                         ["observe_meny_payment_outcome", "read_meny_checkout_receipt"])
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))
        self.assertIsNone(self.state()["pending_checkout"])

    def test_native_meny_checkout_unattributed_vipps_request_survives_restart(self):
        live, ordinary = self.native_checkout_host()
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=ordinary)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        live["lose_merchant"] = True
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        self.assertEqual(self.call(submit, host=ordinary)[0], 1)
        reconcile = {**ref, "action": "reconcile_native"}
        phone = {**ref, "action": "request_vipps"}
        archive = {**ref, "action": "review_unknown", "review_digest": review["review_digest"], "observation_tab_id": "other"}

        live["phase"] = "vipps_waiting"
        self.assertEqual(self.call(reconcile, host=ordinary)[0], 1)  # No original gateway hash or phone permit yet.
        self.assertNotIn("phone", self.state()["native_meny_checkout"])
        state_path = self.root / "state/state.json"
        before_form = state_path.read_bytes()

        def sent_form(frame):
            self.assertEqual(frame["operation"], "observe_meny_vipps_form")
            reply = ordinary(frame)
            reply["result"].update(request_sent=True, control=None)
            return reply

        self.assertEqual(self.call(phone, host=sent_form)[0], 1)
        observed = self.state()["native_meny_checkout"]
        self.assertEqual(observed["phone"]["unattributed_waiting_location_sha256"], live["form_sha256"])
        self.assertEqual(observed["gateway_location_sha256"], live["form_sha256"])
        live.update(phase="vipps_form", direct_transition=True)

        def other_form(frame):
            reply = ordinary(frame)
            reply["result"]["location_sha256"] = "f" * 64
            return reply

        self.assertEqual(self.call(reconcile, host=other_form)[0], 1)
        self.assertEqual(self.state()["native_meny_checkout"], observed)
        state_path.write_bytes(before_form)
        self.assertEqual(self.call(reconcile, host=ordinary)[0], 0)
        live["phase"] = "vipps_waiting"
        original = state_path.read_bytes()
        changes = {}

        def host(frame):
            reply = ordinary(frame)
            if frame["operation"] == "observe_meny_vipps_form":
                reply["result"].update(request_sent=True, control=None)
            reply["result"].update(changes)
            return reply

        for request, wrong_amount in ((reconcile, {"amount_ore": 7000}), (phone, {"amounts_ore": [7000]})):
            for changes in ({"merchant_call_id": str(uuid.uuid4())}, {"location_sha256": "f" * 64}, {"recipient_verified": 1},
                            wrong_amount):
                with self.subTest(request=request["action"], changes=changes):
                    self.assertEqual(self.call(request, host=host)[0], 1)
                    self.assertEqual(state_path.read_bytes(), original)
        for changes in ({"direct_transition": False}, {"control": {"label": "Next", "enabled": True, "count": 1}}):
            self.assertEqual(self.call(phone, host=host)[0], 1)
            self.assertEqual(state_path.read_bytes(), original)

        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        for request in (reconcile, phone):
            for recipient in (False, True):
                with self.subTest(request=request["action"], recipient_verified=recipient):
                    state_path.write_bytes(original)
                    changes = {"recipient_verified": recipient}
                    self.assertEqual(self.call(request, host=host)[0], 1)
                    state = self.state()
                    record = state["native_meny_checkout"]
                    self.assertEqual(set(record["phone"]), {"unattributed_waiting_observed_at", "unattributed_waiting_location_sha256"})
                    self.assertEqual(self.call(reconcile, host=ordinary)[0], 1)
                    self.assertEqual(self.state()["native_meny_checkout"]["phone"], record["phone"])
                    record["merchant"].update(emitted_at=past, expires_at=past)
                    record["expires_at"] = record["hold_expires_at"] = past
                    state_path.write_text(json.dumps(state))
                    before = len(self.frames)
                    self.assertEqual(self.call(phone, host=ordinary)[0], 1)
                    self.assertEqual(self.call({**archive, "recorded_timeout": True}, host=ordinary)[0], 1)
                    self.assertEqual(len(self.frames), before)
                    self.assertEqual(self.state()["pending_checkout"]["native_meny_payment"], ref["checkout_id"])

        state = self.state()
        state["native_meny_checkout"]["quote"]["delivery"]["end_at"] = past
        state_path.write_text(json.dumps(state))
        live["phase"] = "shop_readback"
        shop_review = {key: value for key, value in archive.items() if key != "observation_tab_id"}
        before = len(self.frames)
        value = {"request_id": str(uuid.uuid4()), "request": shop_review}
        self.assertEqual(self.old_checkout_runner("call", value, ordinary)[0], 1)
        rebind = {"tab_id": "synthetic-other-tab", "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                  "checkout_recovery": ref["checkout_id"], "original_payment_closed": True}
        self.assertEqual(self.old_checkout_runner("rebind-tab", rebind, self.replacement_observation_host)[0], 1)
        self.assertEqual(len(self.frames), before)
        code, blocked = self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": shop_review}, ordinary)
        self.assertEqual(code, 1, blocked)
        self.assertIn("original checkout has an open payment", blocked["error"])
        self.assertIsNotNone(self.state()["pending_checkout"])

        def first_timeout(frame):
            if frame["operation"] == "verify_observation_context":
                return None  # The verified timeout must survive a lost account-read reply.
            self.assertEqual(frame["operation"], "observe_expired_meny_vipps")
            args = frame["arguments"]
            identity = {key: args[key] for key in ("merchant_call_id", "phone_call_id", "location_sha256", "tab_id")}
            return self.native_payment_reply(frame, {**identity, "origin": "https://api.vipps.no",
                "path": "/dwo-api-application/v1/deeplink/vippsgateway", "request_pending": False,
                "message": "Oh no, your payment timed out"})

        self.assertEqual(self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": archive}, first_timeout)[0], 1)
        pending = self.state()["native_meny_checkout"]
        self.assertGreater(pending["gateway_timeout"]["observed_at"], pending["phone"]["unattributed_waiting_observed_at"])
        self.assertIsNotNone(self.state()["pending_checkout"])
        live["phase"] = "merchant_confirmed"
        code, confirmed = self.call(reconcile, host=ordinary)
        self.assertEqual(code, 0, confirmed)
        self.assertEqual(confirmed["result"]["status"], "checkout_confirmed")
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))

    @staticmethod
    def checkout_timing_quote(reservation=6900):
        return {"reservation_ore": reservation, "items": {
            "Synthetic oats": {"product_id": PRODUCT, "identity": "Synthetic oats", "quantity": 1, "unit_price_ore": 2000}}}

    def test_native_meny_checkout_cannot_submit_from_an_old_observation(self):
        from unittest.mock import Mock, patch

        from clients import dots_meny_checkout as checkout
        from core import HouseholdError

        now = datetime.now(timezone.utc)
        quote = self.checkout_timing_quote()
        store = Mock()
        store.read.return_value = self.state()
        record = {"status": "checkout_review", "checkout_id": "synthetic-checkout", "review_digest": "approved-digest",
                  "expires_at": (now + timedelta(minutes=5)).isoformat(), "tab": self.binding["tab_id"], "quote": quote}
        review = {"quote": quote, "hold_expires_at": record["expires_at"], "observed_at": now - timedelta(seconds=80)}
        host = Mock(config={"browser_binding": self.binding})
        with (patch.object(checkout, "history", return_value=[]), patch.object(checkout.handoff, "checkout", return_value=review),
              self.assertRaisesRegex(HouseholdError, "observation expired before submission")):
            checkout.submit(host, store, record, {"review_digest": "approved-digest", "approved_reservation_ore": 6900})
        host.dispatch_payment.assert_not_called()

    def test_native_checkout_cart_read_can_finish_after_a_minute_within_its_original_deadline(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from clients import dots_session as session
        from core import HouseholdError

        self.quantity = 7
        start = datetime.now(timezone.utc)
        store = Mock()
        store.read.return_value = {"native_config_sha256": session.dots.digest(session.dots.encoded(self.config))}
        cases = (("checkout", "prepare_native", 180, None, 120), ("checkout", "submit_native", 180, None, 120),
                 ("checkout", "prepare_native", 65, None, 65), ("checkout", "submit_native", 180, 63, 63),
                 ("cart", "get", 180, None, 60), ("checkout", "reconcile_native", 180, None, 60))
        for operation, action, command_end, call_end, expected_end in cases:
            with self.subTest(operation=operation, action=action, command_end=command_end, call_end=call_end):
                elapsed = 0
                frames = []

                def read_cart(deadline):
                    nonlocal elapsed
                    frame, = frames
                    self.assertEqual((frame["operation"], frame["effect"], frame["arguments"]), ("get_cart", "read", {}))
                    self.assertEqual(deadline, expected_end)
                    self.assertEqual(datetime.fromisoformat(frame["expires_at"]), start + timedelta(seconds=expected_end))
                    elapsed = 67
                    return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                            "observed_at": (start + timedelta(seconds=elapsed)).isoformat(), "result": self.snapshot()}

                host = session.NativeHost(store, self.config, SimpleNamespace(line=read_cart), str(uuid.uuid4()),
                                          command_end, {"operation": operation, "action": action})
                with (patch.object(session.time, "monotonic", side_effect=lambda: elapsed),
                      patch.object(session, "datetime") as clock, patch.object(session, "emit", side_effect=frames.append)):
                    clock.now.side_effect = lambda zone: start + timedelta(seconds=elapsed)
                    if expected_end > 67:
                        cart = host.call("get_cart", {}, deadline=call_end)
                        self.assertEqual(cart["items"][0]["quantity"], 7)
                    else:
                        with self.assertRaisesRegex(HouseholdError, "lifetime changed"):
                            host.call("get_cart", {}, deadline=call_end)
                self.assertEqual(len(frames), 1)

    def test_linked_checkout_receipt_shares_its_deadline_with_library_publication(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from clients import dots_meny_library as witness, dots_session as session
        from test_dots_meny_library import NativeLibraryTest

        registration = NativeLibraryTest()
        self.addCleanup(registration.doCleanups)
        registration.setUp()
        registration.call({"operation": "setup", "action": "apply", "keep_current": True})
        self.root, self.binding = registration.root, registration.ctx
        live, storefront = self.native_checkout_host()
        items = [{"product_id": f"/varer/frokost/testpakke-{1234567890100 + n}", "name": f"Testpakke {n}",
                  "quantity": 1, "price": 4.0} for n in range(5)]
        lines = [{"identity": item["name"], "quantity": 1} for item in items]
        start = None
        elapsed = 0
        publication_seconds = 0
        read_seconds = 0

        def read(deadline):
            nonlocal elapsed
            frame = self.frames[-1]
            reply = storefront(frame)
            result = reply["result"]
            if frame["operation"] == "get_cart":
                result.update(items=items, count=5, item_root_count=5, control_count=5)
            elif frame["operation"] == "review_meny_checkout":
                result.update(items={item["product_id"]: 1 for item in items},
                              item_lines=[{**line, "product_id": item["product_id"], "unit_price_ore": 400}
                                          for item, line in zip(items, lines)])
            elif frame["operation"] == "read_meny_checkout_receipt":
                published = json.loads(registration.winner)
                self.assertEqual(published["phase"], "linked_order")
                self.assertEqual(published["linked_orders"][frame["command_id"]], live["order_id"])
                self.assertEqual((frame["effect"], frame["arguments"]), ("read", {"order_id": live["order_id"]}))
                self.assertEqual((elapsed, deadline), (publication_seconds, 120))
                elapsed += read_seconds
                result.update(items=lines, item_count=5)
            if start is not None:
                reply["observed_at"] = (start + timedelta(seconds=elapsed)).isoformat()
            return reply

        def call(action, **fields):
            command = {"request_id": str(uuid.uuid4()), "request": {"operation": "checkout", "action": action, **fields}}
            return witness.execute(self.root, "library-call", {**registration.identity, "command": command},
                                   SimpleNamespace(line=read), session)

        def delayed_library(frame, *streams):
            nonlocal elapsed
            result = registration.exchange(frame, *streams)
            if frame["kind"] == "replace_library_file" and json.loads(registration.winner)["phase"] == "linked_order":
                elapsed += publication_seconds
            return result

        self.enterContext(patch.object(session, "emit", side_effect=self.frames.append))
        prepared = call("prepare_native")["result"]
        self.assertEqual(len(prepared["quote"]["items"]), 5)
        checkout_id = prepared["checkout_id"]
        submitted = call("submit_native", checkout_id=checkout_id, review_digest=prepared["review_digest"],
                         approved_reservation_ore=prepared["quote"]["reservation_ore"])
        self.assertTrue(submitted["ok"], submitted)
        live["phase"] = "merchant_confirmed"
        start = datetime.now(timezone.utc)
        with (patch.object(session.time, "monotonic", side_effect=lambda: elapsed),
              patch.object(session, "datetime") as clock, patch.object(witness.library, "exchange", side_effect=delayed_library)):
            clock.now.side_effect = lambda zone: start + timedelta(seconds=elapsed)
            cases = (("999999", 35, 50, "exact original purchase"), (None, 35, 86, "lifetime changed"),
                     (None, 120, 0, "deadline reached while publishing"), (None, 35, 84, None))
            for receipt_order, publication_seconds, read_seconds, error in cases:
                with self.subTest(receipt_order=receipt_order, publication=publication_seconds, read=read_seconds):
                    elapsed = 0
                    live["receipt_order"] = receipt_order
                    before = len(self.frames)
                    result = call("reconcile_native", checkout_id=checkout_id)
                    if publication_seconds == 120:
                        self.assertEqual(len(self.frames), before)
                    if error:
                        self.assertFalse(result["ok"], result)
                        self.assertIn(error, result["error"])
                        self.assertIsNotNone(self.state()["pending_checkout"])
                    else:
                        self.assertEqual(result["result"]["status"], "checkout_confirmed")
                        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))

    def test_linked_checkout_receipt_keeps_shorter_deadlines_and_excludes_other_orders(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from clients import dots_meny_checkout as checkout, dots_session as session
        from core import HouseholdError

        checkout_id, order_id = str(uuid.uuid4()), "123457"
        start = datetime.now(timezone.utc)
        store = Mock()
        store.read.return_value = {"native_config_sha256": session.dots.digest(session.dots.encoded(self.config)),
                                   "pending_checkout": session.dots_meny_payment.guard_for(checkout_id),
                                   checkout.STATE_KEY: {"checkout_id": checkout_id, "order_id": order_id,
                                                        "confirmation_observed_at": start.isoformat()}}
        cases = ((70, None, order_id, checkout_id, 70), (180, 63, order_id, checkout_id, 63),
                 (180, 0, order_id, checkout_id, 0), (180, None, "999999", checkout_id, 60),
                 (180, None, order_id, None, 60))
        for remaining, explicit, requested, original_id, expected in cases:
            with self.subTest(remaining=remaining, explicit=explicit, order=requested, original=original_id):
                store.read.return_value[checkout.STATE_KEY]["checkout_id"] = original_id
                elapsed = 0
                frames = []
                def read(deadline):
                    nonlocal elapsed
                    frame, = frames
                    self.assertEqual(deadline, expected)
                    self.assertEqual(datetime.fromisoformat(frame["expires_at"]), start + timedelta(seconds=expected))
                    elapsed = 71
                    return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                            "observed_at": (start + timedelta(seconds=elapsed)).isoformat(), "result": {}}
                host = session.NativeHost(store, self.config, SimpleNamespace(line=read), str(uuid.uuid4()), remaining,
                                          {"operation": "checkout", "action": "reconcile_native", "checkout_id": original_id})
                with (patch.object(session.time, "monotonic", side_effect=lambda: elapsed),
                      patch.object(session, "datetime") as clock, patch.object(session, "emit", side_effect=frames.append)):
                    clock.now.side_effect = lambda zone: start + timedelta(seconds=elapsed)
                    with self.assertRaisesRegex(HouseholdError, "deadline reached" if expected == 0 else "lifetime changed"):
                        host.exchange("read_meny_checkout_receipt", {"order_id": requested}, deadline=explicit)
                    self.assertEqual(len(frames), 0 if expected == 0 else 1)

    def test_first_native_checkout_history_has_a_bounded_full_page_read_before_a_fresh_quote(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from clients import dots_meny_checkout as checkout, dots_session as session
        from core import HouseholdError

        start = datetime.now(timezone.utc)
        observed = start + timedelta(seconds=75)
        hold = start + timedelta(minutes=5)
        request = {"operation": "checkout", "action": "submit_native", "review_digest": "approved",
                   "approved_reservation_ore": 6900}
        record = {"status": "checkout_review", "checkout_id": "synthetic-checkout", "review_digest": "approved",
                  "quote": self.checkout_timing_quote(), "tab": self.binding["tab_id"], "hold_expires_at": hold.isoformat()}
        store = Mock()
        store.read.return_value = {**self.state(), "native_config_sha256": session.dots.digest(session.dots.encoded(self.config))}
        cases = ((200, 180, 7000, "checkout changed"), (65, 180, 6900, "lifetime changed"),
                 (200, 74, 6900, "observation expired before submission"), (200, 76, 6900, None))
        for remaining, approval_seconds, reservation, error in cases:
            with self.subTest(command_seconds=remaining, approval_seconds=approval_seconds, reservation=reservation):
                elapsed = 0
                frames = []
                approval_expires = start + timedelta(seconds=approval_seconds)
                record["expires_at"] = approval_expires.isoformat()
                review = {"quote": self.checkout_timing_quote(reservation), "hold_expires_at": hold.isoformat(), "observed_at": observed}

                def reply(deadline):
                    nonlocal elapsed
                    frame, = frames
                    self.assertEqual((frame["operation"], frame["effect"], deadline),
                                     ("read_meny_checkout_history", "read", min(remaining, 120)))
                    self.assertEqual(frame["arguments"], {"page": 1, "limit": 1000})
                    elapsed = 75
                    facts = {"source_origin": "https://meny.no", "source_path": "/trumf-profil/nettbutikk",
                             "authenticated": True, "account_sha256": self.binding["account_sha256"], "ready": True,
                             "order_ids": ["123456"], "empty_verified": False, "page": 1, "newest_first": True,
                             "unfiltered": True, "rows_complete": True, "rendered_row_count": 1}
                    return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                            "observed_at": (start + timedelta(seconds=elapsed)).isoformat(), "result": facts}

                host = session.NativeHost(store, self.config, SimpleNamespace(line=reply), str(uuid.uuid4()), remaining, request)
                host.last_cart = {"items": []}
                with (patch.object(session.time, "monotonic", side_effect=lambda: elapsed),
                      patch.object(session, "datetime") as clock, patch.object(checkout, "datetime", clock),
                      patch.object(session, "emit", side_effect=frames.append),
                      patch.object(checkout.handoff, "checkout", return_value=review) as quote,
                      patch.object(host, "dispatch_payment") as dispatch):
                    clock.now.side_effect = lambda zone: start + timedelta(seconds=elapsed)
                    if error:
                        with self.assertRaisesRegex(HouseholdError, error):
                            checkout.submit(host, store, record, request)
                        dispatch.assert_not_called()
                    else:
                        dispatch.return_value = {"status": "checkout_pending", "checkout_id": record["checkout_id"],
                                                 "merchant": {"ending": "dispatched"}}
                        checkout.submit(host, store, record, request)
                        dispatch.assert_called_once()
                        self.assertEqual(dispatch.call_args.args[4:6], ("merchant", "submit_meny_checkout"))
                        self.assertEqual(dispatch.call_args.args[-1], approval_expires)
                        self.assertEqual(dispatch.call_args.kwargs["payment_expires"], hold)
                self.assertEqual(quote.call_count, int(remaining > 75))
                self.assertEqual([frame["effect"] for frame in frames], ["read"])

    def test_native_meny_checkout_keeps_time_for_the_original_vipps_form(self):
        from unittest.mock import Mock, patch

        from clients import dots_meny_checkout as checkout
        from core import HouseholdError

        now = datetime.now(timezone.utc)
        quote = self.checkout_timing_quote()
        store = Mock()
        store.read.return_value = self.state()
        hold = now + timedelta(seconds=60)
        record = {"status": "checkout_review", "checkout_id": "synthetic-checkout", "review_digest": "approved-digest",
                  "expires_at": hold.isoformat(), "hold_expires_at": hold.isoformat(),
                  "tab": self.binding["tab_id"], "quote": quote}
        request = {"review_digest": "approved-digest", "approved_reservation_ore": 6900}
        review = {"quote": quote, "hold_expires_at": (now + timedelta(seconds=4)).isoformat(), "observed_at": now}
        host = Mock(config={"browser_binding": self.binding}, last_cart={"items": []})
        host.dispatch_payment.return_value = {"merchant": {"ending": "dispatched"}, "status": "checkout_pending",
                                              "checkout_id": record["checkout_id"]}
        with patch.object(checkout, "history", return_value=[]), patch.object(checkout.handoff, "checkout", return_value=review):
            with self.assertRaisesRegex(HouseholdError, "leaves too little time to start Vipps"):
                checkout.submit(host, store, record, request)
            host.dispatch_payment.assert_not_called()
            review["hold_expires_at"] = (hold + timedelta(minutes=1)).isoformat()
            checkout.submit(host, store, record, request)
        self.assertEqual(host.dispatch_payment.call_args.args[-1], hold - timedelta(seconds=45))
        self.assertEqual(host.dispatch_payment.call_args.kwargs["payment_expires"], hold)

    def test_native_meny_payment_permit_expiring_during_commit_is_never_sent(self):
        from contextlib import contextmanager
        from unittest.mock import Mock, patch

        from clients import dots_session as session
        from core import HouseholdError, StateStore

        config = {"household": self.config["household"], "provider": "meny", "browser_binding": self.binding}
        store = StateStore(self.root / "state", config)
        locked = store.locked
        attempt = str(uuid.uuid4())
        pending_guard = session.dots_meny_payment.guard_for(attempt)
        for stage, action, operation, arguments in (
            ("merchant", "submit_native", "submit_meny_checkout",
             {"control": "Til betaling", "before_orders": [], "original_cart_sha256": "a" * 64}),
            ("phone", "request_vipps", "send_meny_vipps_request",
             {"control": "Next", "location_sha256": "b" * 64, "amount_ore": 6900}),
            ("merchant", "change_submit", "submit_meny_edit", {"control": "Send oppdatering"}),
        ):
            with self.subTest(operation=operation):
                now = datetime.now(timezone.utc)
                expires = now + timedelta(minutes=1)
                payment_expires = now + timedelta(minutes=2) if stage == "merchant" else None
                record = {"tab": self.binding["tab_id"], "expires_at": expires.isoformat()}
                key = session.dots_meny_checkout.STATE_KEY
                request_op, pending_status = "checkout", "checkout_pending"
                original_guard = None
                order_fence = None
                if action == "change_submit":
                    key = session.dots_meny_edit.STATE_KEY
                    request_op, pending_status = "orders", "edit_native_pending"
                    record.update(status="edit_review", edit_id=attempt, reduction={"quantity": 0})
                    order_fence = session.dots_meny_edit.order_fence(record)
                else:
                    record.update(status="checkout_review", checkout_id=attempt, quote=self.checkout_timing_quote())
                if stage == "phone":
                    record.update(status=pending_status, merchant={"call_id": str(uuid.uuid4()), "ending": "dispatched"})
                    original_guard = pending_guard
                with locked() as state:
                    state[key] = record
                    state["pending_checkout"] = original_guard
                    state["order_change"] = order_fence
                    state["native_config_sha256"] = session.dots.digest(session.dots.encoded(config))
                monotonic = Mock(return_value=100.0)
                utc = Mock(wraps=datetime)
                utc.now.return_value = now
                deadline = 101.0
                first_write = True

                @contextmanager
                def commit_after_deadline(*, readonly=False):
                    nonlocal first_write
                    with locked(readonly=readonly) as state:
                        yield state
                    if not readonly and first_write:
                        first_write = False
                        saved = store.read()
                        self.assertEqual(saved[key][stage]["reviewed_control"], arguments["control"])
                        self.assertEqual(saved["pending_checkout"], pending_guard)
                        if payment_expires is not None:
                            self.assertEqual(saved[key]["expires_at"], payment_expires.isoformat())
                        if action == "change_submit":
                            utc.now.return_value = now + timedelta(seconds=1)
                        else:
                            monotonic.return_value = deadline

                reader = Mock()
                host = session.NativeHost(store, config, reader, str(uuid.uuid4()), deadline,
                                          request={"operation": request_op, "action": action})
                with (patch.object(store, "locked", commit_after_deadline),
                      patch.object(session.time, "monotonic", monotonic),
                      patch.object(session, "datetime", utc),
                      patch.object(session, "emit") as emit,
                      self.assertRaisesRegex(HouseholdError, "expired before native dispatch")):
                    host.dispatch_payment(key, record, attempt, pending_status, stage, operation, arguments, expires,
                                          payment_expires=payment_expires)
                self.assertFalse(first_write)
                emit.assert_not_called()
                reader.line.assert_not_called()
                self.assertEqual(store.read()[key], record)
                self.assertEqual(store.read()["pending_checkout"], original_guard)
                self.assertEqual(store.read()["order_change"], order_fence)

    def test_native_meny_checkout_retires_a_known_delivered_order_with_unknown_settlement(self):
        live, host = self.native_checkout_host()
        code, prepared = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        self.assertEqual(self.call(submit, host=host)[0], 0)
        reconcile = {**ref, "action": "reconcile_native"}
        live.update(phase="merchant_confirmed", delivered=True, no_payment_pending=False)
        self.assertEqual(self.call(reconcile, host=host)[0], 1)
        self.assertIsNotNone(self.state()["pending_checkout"])
        live["no_payment_pending"] = True
        code, result = self.call(reconcile, host=host)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["status"], "checkout_order_delivered_unverified")
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual(live["merchant_clicks"], 1)
        self.assertEqual(live["phone_clicks"], 0)

    def test_native_meny_checkout_late_approval_keeps_the_fresh_vipps_continuation(self):
        live, host = self.native_checkout_host()
        code, prepared = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        state = self.state()
        original_hold = state["native_meny_checkout"]["hold_expires_at"]
        approval_ends = datetime.now(timezone.utc) + timedelta(seconds=12)
        state["native_meny_checkout"]["expires_at"] = approval_ends.isoformat()
        (self.root / "state/state.json").write_text(json.dumps(state))
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        self.assertEqual(self.call(submit, host=host)[0], 0)
        code, result = self.call({**ref, "action": "request_vipps"}, host=host)
        self.assertEqual(code, 0, result)
        record = self.state()["native_meny_checkout"]
        self.assertEqual(record["expires_at"], original_hold)
        self.assertLessEqual(datetime.fromisoformat(record["merchant"]["expires_at"]), approval_ends + timedelta(seconds=1))
        self.assertGreater(datetime.fromisoformat(record["phone"]["expires_at"]), approval_ends + timedelta(seconds=5))
        self.assertLessEqual(datetime.fromisoformat(record["phone"]["expires_at"]), datetime.fromisoformat(record["expires_at"]))
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 1))

    def test_native_meny_checkout_requires_two_fresh_reads_before_archiving_unlinked_purchase(self):
        live, host = self.native_checkout_host()
        live["history"] = [str(123460 - i) for i in range(7)]
        code, prepared = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"], "review_digest": review["review_digest"]}
        submit = {**ref, "action": "submit_native", "approved_reservation_ore": 6900}
        live.update(lose_merchant=True, rows_complete=False)
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(live["merchant_clicks"], 0)
        live["rows_complete"] = True
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(live["merchant_clicks"], 1)
        inspect = {**ref, "action": "review_unknown"}
        tab = "synthetic-observation-tab"
        rebind = {"tab_id": tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                  "checkout_recovery": ref["checkout_id"], "original_payment_closed": True}
        before = len(self.frames)
        self.assertEqual(self.call(inspect, host=host)[0], 1)
        self.assertEqual(self.run_session("rebind-tab", rebind)[0], 1)
        self.assertEqual(len(self.frames), before)
        state = self.state()
        record = state["native_meny_checkout"]
        old = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        record["merchant"].update(emitted_at=old, expires_at=old)
        (self.root / "state/state.json").write_text(json.dumps(state))
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # The original delivery is still in the future.
        self.assertEqual(self.run_session("rebind-tab", {**rebind, "original_payment_closed": False})[0], 1)
        self.assertEqual(self.run_session("rebind-tab", rebind, self.replacement_observation_host)[0], 0)
        self.binding["tab_id"] = tab
        self.assertEqual(self.call({"operation": "checkout", "action": "request_vipps",
                                    "checkout_id": ref["checkout_id"]}, host=host)[0], 1)
        state = self.state()
        record = state["native_meny_checkout"]
        record["quote"]["delivery"]["end_at"] = record["expires_at"] = record["hold_expires_at"] = old
        (self.root / "state/state.json").write_text(json.dumps(state))
        live.update(phase="shop_readback", closed=False)
        self.assertEqual(self.call(inspect, host=host)[0], 1)
        live.update(closed=True, rows_complete=False)
        self.assertEqual(self.call(inspect, host=host)[0], 1)
        live["rows_complete"] = True
        live["history"][-1] = "999999"
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # Initial five entries and count match.
        live["history"][-1] = "123454"
        code, seen = self.call(inspect, host=host)
        self.assertEqual(code, 0, seen)
        observed = seen["result"]["unknown_review"]
        self.assertEqual(observed["order_count"], 7)
        accept = {**ref, "action": "accept_unknown", "recovery_digest": observed["recovery_digest"],
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "no_payment_or_submission_pending": True}
        self.assertEqual(self.call({**accept, "recovery_digest": "e" * 64}, host=host)[0], 1)
        self.assertEqual(self.call({**accept, "no_payment_or_submission_pending": False}, host=host)[0], 1)
        self.quantity = 2
        self.assertEqual(self.call(accept, host=host)[0], 1)
        self.assertIsNotNone(self.state()["pending_checkout"])
        self.quantity = 1
        live["expired_hold_cleared"] = True
        self.assertEqual(self.call(accept, host=host)[0], 1)  # Same goods, changed accepted recovery evidence.
        code, refreshed = self.call(inspect, host=host)
        self.assertEqual(code, 0, refreshed)
        self.assertFalse(refreshed["result"]["unknown_review"]["expired_delivery_still_selected"])
        accept["recovery_digest"] = refreshed["result"]["unknown_review"]["recovery_digest"]
        accept_id = str(uuid.uuid4())
        code, closed = self.call(accept, accept_id, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "checkout_archived_unknown")
        self.assertEqual(closed["result"]["payment_outcome"], "unknown")
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))
        receipt = self.state()["native_meny_unknown_receipts"]["native_meny_checkout"][ref["checkout_id"]]
        self.assertEqual(receipt["acceptance_command_id"], accept_id)
        self.assertEqual(receipt["merchant"]["before_order_count"], 7)
        self.assertIn("call_id", receipt["merchant"])
        (self.root / "calls" / accept_id / "result.json").unlink()  # The durable ending precedes result publication.
        live["expired_hold_cleared"] = False
        self.assertEqual(self.call({"operation": "checkout", "action": "prepare_native"}, host=host)[0], 0)
        before = len(self.frames)
        read = {"operation": "checkout", "action": "reconcile_native", "checkout_id": ref["checkout_id"]}
        code, historical = self.call(read, host=host)
        self.assertEqual(code, 0, historical)
        self.assertEqual(historical["result"]["observation_scope"], "historical")
        self.assertEqual(historical["result"]["payment_outcome"], "unknown")
        for stage in ("merchant_dispatch", "vipps_dispatch"):
            self.assertEqual(historical["result"][stage], closed["result"][stage])
        self.assertEqual(len(self.frames), before)

    def test_native_meny_checkout_inspect_pending_preserves_original_guard(self):
        live, host = self.native_checkout_host()
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"], "review_digest": review["review_digest"]}
        live["lose_merchant"] = True
        self.assertEqual(self.call({**ref, "action": "submit_native", "approved_reservation_ore": 6900}, host=host)[0], 1)
        self.assertEqual(self.call({"operation": "checkout", "action": "reconcile_native",
                                    "checkout_id": ref["checkout_id"]}, host=host)[0], 0)
        tab = "synthetic-observation-tab"
        request = {**ref, "action": "inspect_pending", "observation_tab_id": tab}
        identity = {key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")}

        def observation(frame):
            self.assertEqual(frame["effect"], "read")
            self.assertEqual(frame["scope"], "current_account_observation")
            self.assertEqual(frame["browser_binding"], {"origin": self.binding["origin"],
                             "browser_id": self.binding["browser_id"], "tab_id": tab})
            operation = frame["operation"]
            if operation == "verify_observation_context":
                return self.replacement_observation_host(frame)
            self.assertIn(operation, ("read_meny_checkout_history", "delivery_context", "get_cart"))
            observed = host(frame)["result"]
            if operation == "get_cart":
                observed = {"source_url": "https://meny.no/varer", "new_cart": True, "snapshot": observed}
            if operation == "delivery_context" and live.get("changed_address"):
                observed["address_sha256"] = "d" * 64
            context = {**identity, "account_verified_before_and_after": True}
            if live.get("wrong_account"):
                context["account_sha256"] = "f" * 64
            reply = {**self.native_payment_reply(frame, {"verified_context": context, "observation": observed}),
                     "browser_binding": frame["browser_binding"]}
            if operation == "get_cart":
                live["last_cart_observed"] = reply["observed_at"]
            return reply

        def inspect(body=request, command_id=None):
            return self.run_session("recover-expired-checkout",
                                    {"request_id": command_id or str(uuid.uuid4()), "request": body}, observation)

        before = len(self.frames)
        self.assertEqual(inspect()[0], 1)  # Original leases are still live.
        saved = self.state()
        record = saved["native_meny_checkout"]
        expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        record["merchant"].update(emitted_at=expired, expires_at=expired)
        record["expires_at"] = record["hold_expires_at"] = expired
        path = self.root / "state/state.json"
        path.write_text(json.dumps(saved))
        original_state = path.read_bytes()
        self.assertEqual(inspect({**request, "review_digest": "f" * 64})[0], 1)
        self.assertEqual(inspect({**request, "checkout_id": str(uuid.uuid4())})[0], 1)
        self.assertEqual(inspect({**request, "observation_tab_id": self.binding["tab_id"]})[0], 1)
        self.assertEqual(inspect({key: value for key, value in request.items() if key != "observation_tab_id"})[0], 1)
        self.assertEqual(len(self.frames), before)
        command_id = str(uuid.uuid4())
        code, reply = inspect(command_id=command_id)
        self.assertEqual(code, 0, reply)
        expected = {"status": "checkout_pending", "checkout_id": ref["checkout_id"], "observation_scope": "fresh",
                    "observed_at": live["last_cart_observed"],
                    "evidence_kind": "host_attested_rendered_ui", "backend_freshness": "unverified",
                    "merchant_dispatch": {"status": "outcome_unknown", "reviewed_control": "Til betaling"},
                    "vipps_dispatch": {"status": "no_permit_recorded"}, "vipps_click_acknowledged": False,
                    "dispatch": False, "history_anchor_intact": True, "complete_history_unchanged": True, "candidate_count": 0,
                    "original_cart_unchanged": True, "original_address_unchanged": True, "merchant_click_acknowledged": False,
                    "phone_permit_issued": False, "vipps_request_observed": False, "unattributed_vipps_waiting_recorded": False,
                    "gateway_location_recorded": True, "direct_transition_recorded": False, "terminal_timeout_recorded": False,
                    "terminal_timeout_conflicted": False,
                    "linked_order_recorded": False}
        self.assertEqual(reply["result"], expected)
        self.assertEqual([frame["operation"] for frame in self.frames[before:]],
                         ["verify_observation_context", "read_meny_checkout_history", "delivery_context", "get_cart"])
        before = len(self.frames)
        self.assertEqual(inspect(command_id=command_id)[1]["result"], {**expected, "observation_scope": "historical"})
        self.assertEqual(len(self.frames), before)
        live["history"].insert(0, "123459")
        live["changed_address"] = True
        self.quantity = 2
        self.assertEqual(inspect()[1]["result"], {**expected, "observed_at": live["last_cart_observed"],
                         "candidate_count": 1, "complete_history_unchanged": False,
                         "original_address_unchanged": False, "original_cart_unchanged": False})
        live["history"].pop()
        changed = inspect()[1]["result"]
        self.assertFalse(changed["history_anchor_intact"])
        self.assertIsNone(changed["candidate_count"])
        live["wrong_account"] = True
        self.assertEqual(inspect()[0], 1)
        live.update(wrong_account=False, rows_complete=False)
        self.assertEqual(inspect()[0], 1)
        self.assertEqual(path.read_bytes(), original_state)
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))

    def test_native_meny_checkout_new_prefix_empty_cart_never_links_a_candidate(self):
        live, host = self.native_checkout_host()
        live["history"] = ["123453", "123451"]
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"], "review_digest": review["review_digest"]}
        live["lose_merchant"] = True
        self.assertEqual(self.call({**ref, "action": "submit_native", "approved_reservation_ore": 6900}, host=host)[0], 1)
        state = self.state()
        old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        record = state["native_meny_checkout"]
        record["merchant"].update(emitted_at=old, expires_at=old)
        record["quote"]["delivery"]["end_at"] = record["expires_at"] = record["hold_expires_at"] = old
        (self.root / "state/state.json").write_text(json.dumps(state))
        tab = "synthetic-observation-tab"
        rebind = {"tab_id": tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                  "checkout_recovery": ref["checkout_id"], "original_payment_closed": True}
        self.assertEqual(self.run_session("rebind-tab", rebind, self.replacement_observation_host)[0], 0)
        self.binding["tab_id"] = tab
        self.quantity = 0
        live.update(phase="shop_readback", expired_hold_cleared=True)
        inspect = {**ref, "action": "review_unknown"}
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # Empty cart with unchanged history.
        live["history"] = ["123458", "123451", "123453"]
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # Original page reordered.
        live["history"] = ["123458", "123453"]
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # An original row disappeared.
        live["history"] = ["123458", "123457", "123453", "123451"]
        self.quantity = 2
        self.assertEqual(self.call(inspect, host=host)[0], 1)  # Unrelated, nonempty cart.
        self.quantity = 0
        code, preview = self.call(inspect, host=host)
        self.assertEqual(code, 0, preview)
        seen = preview["result"]["unknown_review"]
        self.assertEqual((seen["candidate_count"], seen["cart_scope"]), (2, "empty_ordinary_cart"))
        self.assertFalse(seen["complete_history_unchanged"])
        accept = {**ref, "action": "accept_unknown", "recovery_digest": seen["recovery_digest"],
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "no_payment_or_submission_pending": True}
        live["history"][:2] = ["123459", "123457"]
        self.assertEqual(self.call(accept, host=host)[0], 1)  # Same count, different candidate.
        live["history"][:2] = ["123458", "123457"]
        code, result = self.call(accept, host=host)
        self.assertEqual(code, 0, result)
        self.assertNotIn("order_id", result["result"])
        self.assertEqual(result["result"]["order_creation"], "unknown")
        self.assertFalse(result["result"]["replay_authorized"])
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))

    def test_native_meny_checkout_timeout_requires_original_gateway_and_an_unchanged_account(self):
        self.check_meny_timeout_recovery(with_phone=True)

    def test_native_meny_checkout_timeout_after_stopped_phone_permit(self):
        self.check_meny_timeout_recovery(with_phone=True, stopped_phone=True)

    def test_native_meny_checkout_timeout_before_any_phone_frame(self):
        self.check_meny_timeout_recovery(with_phone=False)

    def test_native_meny_checkout_timeout_with_retained_original_transition_trace(self):
        self.check_meny_timeout_recovery(with_phone=False, retained=True)

    def test_native_meny_checkout_records_verified_timeout_before_a_failed_account_read(self):
        self.check_meny_timeout_recovery(with_phone=False, recorded=True)

    def test_native_meny_shop_grounded_archive_cannot_be_replayed_as_a_timeout(self):
        self.check_meny_timeout_recovery(with_phone=False, shop_archive=True)

    def check_meny_timeout_recovery(self, *, with_phone, retained=False, recorded=False, shop_archive=False, stopped_phone=False):
        from clients import dots_meny_delivery, dots_session
        from meny import CHECKOUT_URL

        live, ordinary = self.native_checkout_host()
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=ordinary)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        live["lose_merchant"] = not with_phone
        self.assertEqual(self.call(submit, host=ordinary)[0], 0 if with_phone else 1)
        phone = {**ref, "action": "request_vipps"}
        if stopped_phone:
            def stop_request(frame):
                if frame["operation"] == "send_meny_vipps_request":
                    return self.native_payment_reply(frame, dots_session.PRE_CLICK_STOP)
                return ordinary(frame)

            self.assertEqual(self.call(phone, host=stop_request)[0], 0)
            live["phase"] = "vipps_waiting"
        elif with_phone:
            live["lose_phone"] = True
            self.assertEqual(self.call(phone, host=ordinary)[0], 1)
        self.assertEqual(self.call({**ref, "action": "reconcile_native"}, host=ordinary)[0], int(stopped_phone))
        state = self.state()
        record = state["native_meny_checkout"]
        journal = self.root / "state/state.json"
        if with_phone and not stopped_phone:
            known_wait = record["phone"]["request_observed_at"]
            record["status"] = "checkout_pending"  # Previously released runner's attributed waiting journal.
            journal.write_text(json.dumps(state))
            self.assertEqual(self.call({**ref, "action": "reconcile_native"}, host=ordinary)[0], 0)
            state = self.state()
            record = state["native_meny_checkout"]
            self.assertEqual(record["status"], "checkout_recovery_pending")
            self.assertEqual(record["phone"]["request_observed_at"], known_wait)
            before = len(self.frames)
            legacy_read = {"request_id": str(uuid.uuid4()), "request": {**ref, "action": "reconcile_native"}}
            self.assertEqual(self.old_checkout_runner("call", legacy_read, ordinary)[0], 1)
            self.assertEqual(len(self.frames), before)
        retired = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        record["merchant"].update(emitted_at=retired, expires_at=retired)
        if retained:
            emitted = datetime.fromisoformat(retired)
            permit_end = emitted + timedelta(seconds=40)
            hold_end = emitted + timedelta(seconds=38)
            record["merchant"]["expires_at"] = permit_end.isoformat()
            record["expires_at"] = record["hold_expires_at"] = hold_end.isoformat()
            clicked = hold_end - timedelta(seconds=4.462)
            trace = {"checkout_id": record["checkout_id"], "merchant_command_id": record["merchant"]["command_id"],
                     "merchant_call_id": record["merchant"]["call_id"], "browser_id": self.binding["browser_id"],
                     "tab_id": self.binding["tab_id"], "location_sha256": record["gateway_location_sha256"], "amount_ore": 6900,
                     "source": "retained_contemporaneous_browser_trace", "checkout_url": CHECKOUT_URL, "control": "Til betaling",
                     "merchant": "MENY", "currency": "NOK", "origin": "https://api.vipps.no",
                     "path": "/dwo-api-application/v1/deeplink/vippsgateway", "original_artifacts_reopened": True,
                     "click_observed": True, "click_count": 1, "direct_transition": True, "no_intervening_click_or_navigation": True,
                     "request_sent": False, "request_pending": False, "clicked_at": clicked.isoformat(),
                     "form_observed_at": (clicked + timedelta(seconds=21.255)).isoformat(), "artifact_sha256": ["a" * 64, "b" * 64]}
        if with_phone:
            record["phone"]["expires_at"] = retired
        if stopped_phone:
            past = datetime.fromisoformat(retired)
            record["merchant"].update(emitted_at=(past - timedelta(seconds=60)).isoformat(),
                                      observed_at=(past - timedelta(seconds=30)).isoformat(),
                                      expires_at=(past - timedelta(seconds=20)).isoformat())
            record["phone"].update(emitted_at=(past - timedelta(seconds=15)).isoformat(),
                                   observed_at=(past - timedelta(seconds=5)).isoformat())
        journal.write_text(json.dumps(state))

        observation_tab = "synthetic-observation-tab"
        account = {key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")}
        freshness = {"correct_gateway": False, "timeout_message": "Oh no, your payment timed out"}

        def recovery(frame):
            operation = frame["operation"]
            if operation == "read_retained_meny_vipps_transition":
                self.assertTrue(retained)
                self.assertEqual(frame["effect"], "read")
                self.assertEqual(frame["browser_binding"], self.binding)
                self.assertEqual(frame["arguments"], {key: trace[key] for key in
                    ("checkout_id", "merchant_command_id", "merchant_call_id", "browser_id", "tab_id", "location_sha256", "amount_ore")})
                projection = {**trace, **freshness.get("trace_change", {})}
                projection["evidence_sha256"] = dots_meny_delivery.digest(projection) if not freshness.get("bad_digest") else "8" * 64
                return self.native_payment_reply(frame, projection)
            if operation == "observe_expired_meny_vipps":
                self.assertFalse(freshness.get("gateway_tab_retired"), "reopened the retired payment tab")
                self.assertEqual(frame["browser_binding"], self.binding)
                identity = {key: frame["arguments"][key] for key in ("merchant_call_id", "phone_call_id", "location_sha256", "tab_id")}
                if not freshness["correct_gateway"]:
                    identity["location_sha256"] = "f" * 64
                return self.native_payment_reply(frame, {**identity, "origin": "https://api.vipps.no",
                    "path": "/dwo-api-application/v1/deeplink/vippsgateway", "request_pending": freshness.get("request_pending", False),
                    "message": freshness["timeout_message"]})
            self.assertEqual(frame["scope"], "current_account_observation")
            self.assertEqual(frame["browser_binding"]["tab_id"], observation_tab)
            if operation == "verify_observation_context":
                result = {**account, "authenticated": True, "new_cart": True}
            else:
                observed = ordinary(frame)["result"]
                if operation == "get_cart":
                    observed = {"source_url": "https://meny.no/varer", "new_cart": True, "snapshot": observed}
                result = {"verified_context": {**account, "account_verified_before_and_after": True}, "observation": observed}
            return {**self.native_payment_reply(frame, result), "browser_binding": frame["browser_binding"]}

        check = {**ref, "action": "review_unknown", "review_digest": review["review_digest"], "observation_tab_id": observation_tab}
        if retained:
            check["retained_transition_trace"] = True

        def recover(request, command_id=None):
            return self.run_session("recover-expired-checkout", {"request_id": command_id or str(uuid.uuid4()), "request": request}, recovery)

        def reconcile_outcome(changes=None):
            def observe(frame):
                reply = ordinary(frame)
                self.assertEqual(frame["operation"], "observe_meny_payment_outcome")
                return {**reply, "result": {**reply["result"], **(changes or {})}}

            return self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()),
                                    "request": {**ref, "action": "reconcile_native"}}, observe)

        def legacy_checkout(request, command_id=None):
            return self.old_checkout_runner("call", {"request_id": command_id or str(uuid.uuid4()), "request": request}, ordinary)

        if not retained:
            before = len(self.frames)
            code, error = recover(check)
            self.assertEqual(code, 1, error)
            self.assertIn("hold and continuation to expire", error["error"])
            self.assertEqual(len(self.frames), before)
            self.assertNotIn("gateway_timeout", self.state()["native_meny_checkout"])
            record["expires_at"] = record["hold_expires_at"] = retired
            journal.write_text(json.dumps(state))
        if with_phone:
            original = journal.read_bytes()
            if stopped_phone:
                invalid = json.loads(original)
                stopped = invalid["native_meny_checkout"]["phone"]
                stopped["observed_at"] = stopped["expires_at"]
                journal.write_text(json.dumps(invalid))
                before = len(self.frames)
                code, late_stop = recover(check)
                self.assertEqual(code, 1, late_stop)
                self.assertIn("observed MENY Vipps request against the original permit", late_stop["error"])
                self.assertEqual(len(self.frames), before)
                journal.write_bytes(original)
            record["quote"]["delivery"]["end_at"] = retired
            journal.write_text(json.dumps(state))
            shop_review = {key: value for key, value in check.items() if key != "observation_tab_id"}
            live["phase"] = "shop_readback"
            code, blocked = self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": shop_review}, ordinary)
            self.assertEqual(code, 1, blocked)
            self.assertIn("original checkout has an open payment", blocked["error"])
            journal.write_bytes(original)
            live["phase"] = "vipps_waiting"

        self.assertEqual(recover({**check, "observation_tab_id": self.binding["tab_id"]})[0], 1)
        self.assertEqual(recover({"operation": "checkout", "action": "prepare_native"})[0], 1)
        self.assertEqual(recover(check)[0], 1)
        freshness["correct_gateway"] = True
        if retained:
            saved = self.root / "state/state.json"
            original = saved.read_bytes()
            legacy_wait = json.loads(original)
            legacy_wait["native_meny_checkout"]["phone"] = {"unattributed_waiting_observed_at": datetime.now(timezone.utc).isoformat()}
            saved.write_text(json.dumps(legacy_wait))
            before = len(self.frames)
            code, unknown_gateway = recover(check)
            self.assertEqual(code, 1, unknown_gateway)
            self.assertIn("waiting observation did not record its gateway identity", unknown_gateway["error"])
            self.assertEqual([frame["operation"] for frame in self.frames[before:]], ["read_retained_meny_vipps_transition"])
            self.assertNotIn("gateway_timeout", self.state()["native_meny_checkout"])
            saved.write_bytes(original)
            already_acknowledged = json.loads(original)
            merchant = already_acknowledged["native_meny_checkout"]["merchant"]
            merchant.update(ending="dispatched", observed_at=(clicked + timedelta(milliseconds=1)).isoformat())
            saved.write_text(json.dumps(already_acknowledged))
            freshness["trace_change"] = {"clicked_at": (clicked + timedelta(milliseconds=2)).isoformat()}
            code, out_of_order = recover(check)
            self.assertEqual(code, 1, out_of_order)
            self.assertIn("does not match its original acknowledgement", out_of_order["error"])
            freshness["trace_change"] = {}
            self.assertEqual(recover(check)[0], 0)
            saved.write_bytes(original)
            for field in ("hold_expires_at", "call_id"):
                incomplete = json.loads(original)
                pending = incomplete["native_meny_checkout"]
                if field == "hold_expires_at":
                    del pending[field]
                else:
                    pending["merchant"][field] = "legacy-noncanonical-call"
                saved.write_text(json.dumps(incomplete))
                before = len(self.frames)
                self.assertEqual(recover(check)[0], 1)
                self.assertEqual(len(self.frames), before)
            saved.write_bytes(original)
            for change in ({"source": "operator_reconstruction"}, {"original_artifacts_reopened": False},
                           {"merchant_command_id": str(uuid.uuid4())}, {"merchant_call_id": str(uuid.uuid4())},
                           {"location_sha256": "3" * 64}, {"tab_id": "unrelated-tab"}, {"amount_ore": 6901},
                           {"click_count": 2}, {"no_intervening_click_or_navigation": False}, {"request_sent": True},
                           {"artifact_sha256": []}, {"clicked_at": (emitted - timedelta(seconds=1)).isoformat()},
                           {"clicked_at": hold_end.isoformat()}, {"clicked_at": permit_end.isoformat()},
                           {"form_observed_at": clicked.isoformat()}, {"form_observed_at": (emitted + timedelta(minutes=3)).isoformat()}):
                with self.subTest(changed=change):
                    freshness["trace_change"] = change
                    self.assertEqual(recover(check)[0], 1)
            freshness["trace_change"] = {}
            freshness["bad_digest"] = True
            self.assertEqual(recover(check)[0], 1)
            freshness["bad_digest"] = False
            self.assertNotIn("unknown_review", self.state()["native_meny_checkout"])
        elif not with_phone:
            code, weak = recover(check)
            self.assertEqual(code, 1, weak)
            self.assertIn("original direct MENY transition", weak["error"])
            live["direct_transition"] = True
            code, linked = reconcile_outcome()
            self.assertEqual(code, 0, linked)
        freshness["timeout_message"] = "Oh no, your payment timed out. Your payment may have been collected."
        self.assertEqual(recover(check)[0], 1)
        if recorded:
            pending = self.state()["native_meny_checkout"]
            self.assertNotIn("gateway_timeout", pending)
            before = len(self.frames)
            self.assertEqual(recover({**check, "recorded_timeout": True})[0], 1)
            self.assertEqual(len(self.frames), before)
        freshness["timeout_message"] = "Oh no, your payment timed out"
        live["history"].insert(0, "123459")
        self.assertEqual(recover(check)[0], 1)
        if shop_archive:
            live["history"].pop(0)
            live["phase"] = "shop_readback"
            shop_review = {key: value for key, value in check.items() if key != "observation_tab_id"}
            rebind = {"tab_id": observation_tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                      "checkout_recovery": ref["checkout_id"], "original_payment_closed": True}
            before = len(self.frames)
            self.assertEqual(recover(shop_review)[0], 1)
            self.assertEqual(self.run_session("recover-checkout-tab", rebind)[0], 1)
            self.assertEqual(len(self.frames), before)
            after_delivery = self.state()
            pending = after_delivery["native_meny_checkout"]
            self.assertIn("gateway_timeout", pending)
            pending["quote"]["delivery"]["end_at"] = retired
            journal.write_text(json.dumps(after_delivery))
            self.assertEqual(self.run_session("recover-checkout-tab", {**rebind, "original_payment_closed": False})[0], 1)
            self.assertEqual(self.run_session("recover-checkout-tab", {**rebind, "checkout_recovery": str(uuid.uuid4())})[0], 1)
            code, rebound = self.run_session("recover-checkout-tab", rebind, self.replacement_observation_host)
            self.assertEqual(code, 0, rebound)
            self.assertIs(rebound["result"]["writes_enabled"], False)
            saved = journal.read_bytes()
            legacy_rebound = json.loads(saved)
            del legacy_rebound[dots_session.TAB_REBIND]["request_sha256"]
            journal.write_text(json.dumps(legacy_rebound))
            before = len(self.frames)
            self.assertEqual(self.run_session("recover-checkout-tab", {**rebind, "checkout_recovery": str(uuid.uuid4())})[0], 1)
            self.assertEqual(len(self.frames), before)
            journal.write_bytes(saved)
            self.assertEqual(self.run_session("recover-checkout-tab", rebind)[1]["result"]["observation_scope"], "historical")
            self.binding["tab_id"] = observation_tab
            code, preview = self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": shop_review}, ordinary)
            self.assertEqual(code, 0, preview)
            unknown = preview["result"]["unknown_review"]
            self.assertIs(unknown["no_payment_pending"], True)
            self.assertNotIn("terminal_gateway_verified", unknown)
            shop_accept = {**shop_review, "action": "accept_unknown", "recovery_digest": unknown["recovery_digest"],
                           "owner_accepted_unknown": True, "original_executor_stopped": True,
                           "no_payment_or_submission_pending": True}
            code, archived = self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": shop_accept}, ordinary)
            self.assertEqual(code, 0, archived)
            self.assertEqual(archived["result"]["status"], "checkout_archived_unknown")
            before = len(self.frames)
            early = {**shop_accept, "observation_tab_id": observation_tab, "owner_confirmed_vipps_unapproved": True}
            for stale in (early, {**early, "recorded_timeout": True}):
                code, error = recover(stale)
                self.assertEqual(code, 1, error)
                self.assertIn("originally accepted unknown MENY checkout receipt", error["error"])
            self.assertEqual(len(self.frames), before)
            self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 0))
            return
        if recorded:
            pending = self.state()["native_meny_checkout"]
            timeout = pending["gateway_timeout"]
            self.assertNotIn("unknown_review", pending)
            self.assertIsNotNone(self.state()["pending_checkout"])
            self.assertEqual(timeout["merchant_call_id"], pending["merchant"]["call_id"])
            self.assertEqual(timeout["location_sha256"], pending["gateway_location_sha256"])
            # Earlier runners only recognize checkout_pending. A command using
            # that boundary must stop before it can read an active gateway and
            # leave the newer recorded timeout unchanged.
            before = len(self.frames)
            code, blocked = legacy_checkout({**ref, "action": "reconcile_native"})
            self.assertEqual(code, 1, blocked)
            self.assertIn("reconcile the original MENY operation", blocked["error"])
            self.assertEqual(len(self.frames), before)
            self.assertEqual(self.state()["native_meny_checkout"], pending)
            freshness["gateway_tab_retired"] = True
            check["recorded_timeout"] = True
            self.assertEqual(recover(check)[0], 1)  # An actual timeout never overrides the new order candidate.
        live["history"].pop(0)
        preview_id = str(uuid.uuid4())
        code, prepared = recover(check, preview_id)
        self.assertEqual(code, 0, prepared)
        observed = prepared["result"]["unknown_review"]
        self.assertTrue(observed["terminal_gateway_verified"])
        self.assertTrue(observed["complete_history_unchanged"])
        if recorded:
            self.assertEqual(prepared["result"]["terminal_observation_scope"], "historical")
            self.assertEqual(observed["terminal_gateway_observed_at"], timeout["observed_at"])
            self.assertGreater(observed["observed_at"], timeout["observed_at"])
        else:
            self.assertEqual(prepared["result"]["terminal_observation_scope"], "fresh")
            before = len(self.frames)
            stored = json.loads((self.root / "calls" / preview_id / "result.json").read_bytes())
            self.assertEqual(stored["result"]["terminal_observation_scope"], "historical")
            replay = recover(check, preview_id)[1]["result"]
            self.assertEqual((replay["observation_scope"], replay["terminal_observation_scope"]), ("historical", "historical"))
            old_replay = legacy_checkout(check, preview_id)[1]["result"]
            self.assertEqual(old_replay, replay)
            self.assertEqual(len(self.frames), before)
        self.assertIs(observed["phone_permit_issued"], with_phone)
        if not with_phone:
            self.assertEqual(self.call(phone, host=ordinary)[0], 1)  # A reviewed terminal form cannot resume.
        self.assertIsNotNone(self.state()["pending_checkout"])
        accept = {**check, "action": "accept_unknown", "recovery_digest": observed["recovery_digest"],
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "no_payment_or_submission_pending": True,
                  "owner_confirmed_vipps_unapproved": True}
        self.assertEqual(recover({**accept, "owner_confirmed_vipps_unapproved": False})[0], 1)
        if retained:
            self.assertEqual(observed["retained_transition_trace"]["artifact_sha256"], trace["artifact_sha256"])
            self.assertNotIn("gateway_transition_observed_at", self.state()["native_meny_checkout"])
            saved = journal.read_bytes()
            foreign_trace = {**trace, "checkout_id": str(uuid.uuid4())}
            foreign_trace["evidence_sha256"] = dots_meny_delivery.digest(foreign_trace)
            stored_check = {key: value for key, value in check.items() if key != "retained_transition_trace"}
            for damaged in ({}, foreign_trace, {**observed["retained_transition_trace"], "evidence_sha256": "8" * 64}):
                torn = json.loads(saved)
                torn["native_meny_checkout"]["gateway_timeout"]["retained_transition_trace"] = damaged
                journal.write_text(json.dumps(torn))
                before = len(self.frames)
                self.assertEqual(recover({**stored_check, "recorded_timeout": True})[0], 1)
                self.assertEqual(len(self.frames), before)
            journal.write_bytes(saved)
            freshness["trace_change"] = {"artifact_sha256": ["5" * 64, "6" * 64]}
            self.assertEqual(recover(accept)[0], 1)
            self.assertIn("unknown_review", self.state()["native_meny_checkout"])
            freshness["trace_change"] = {"clicked_at": (clicked + timedelta(milliseconds=1)).isoformat()}
            self.assertEqual(recover(accept)[0], 1)
            freshness["trace_change"] = {}
        if with_phone or recorded:
            saved = journal.read_bytes()
            corrupt = json.loads(saved)
            pending = corrupt["native_meny_checkout"]
            too_late = datetime.fromisoformat(pending["gateway_timeout"]["observed_at"]) + timedelta(microseconds=1)
            if stopped_phone:
                pending["phone"]["unattributed_waiting_observed_at"] = too_late.isoformat()
            elif with_phone:
                pending["phone"]["request_observed_at"] = too_late.isoformat()
            else:
                pending["gateway_transition_observed_at"] = too_late.isoformat()
            journal.write_text(json.dumps(corrupt))
            before = len(self.frames)
            self.assertEqual(recover({**check, "recorded_timeout": True})[0], 1)
            self.assertEqual(len(self.frames), before)
            journal.write_bytes(saved)
            for changed in ({"location_sha256": "9" * 64}, {"merchant_call_id": str(uuid.uuid4())}, {"recipient_verified": 1}):
                self.assertEqual(reconcile_outcome(changed)[0], 1)
            self.assertIn("unknown_review", self.state()["native_meny_checkout"])
            if with_phone:
                freshness["request_pending"] = True
                self.assertEqual(recover(accept)[0], 1)
                freshness["request_pending"] = False
                self.assertEqual(recover({**check, "recorded_timeout": True})[0], 1)
                code, reviewed = recover(check)
                self.assertEqual(code, 0, reviewed)
                accept["recovery_digest"] = reviewed["result"]["unknown_review"]["recovery_digest"]
            code, active = reconcile_outcome()
            self.assertEqual(code, int(stopped_phone), active)
            if not stopped_phone:
                self.assertEqual(active["result"]["payment_state"], "vipps_waiting" if with_phone else "vipps_form")
        if retained or with_phone or recorded:
            pending = self.state()["native_meny_checkout"]
            self.assertNotIn("unknown_review", pending)
            self.assertIsNotNone(self.state()["pending_checkout"])
            recorded_check = {key: value for key, value in check.items() if key != "retained_transition_trace"}
            recorded_accept = {key: value for key, value in accept.items() if key != "retained_transition_trace"}
            self.assertEqual(recover({**recorded_check, "recorded_timeout": True})[0], 1)
            self.assertEqual(recover({**recorded_accept, "recorded_timeout": True})[0], 1)
            freshness["gateway_tab_retired"] = False
            live_check = {key: value for key, value in check.items() if key != "recorded_timeout"}
            code, renewed = recover(live_check)
            self.assertEqual(code, 0, renewed)
            observed = renewed["result"]["unknown_review"]
            self.assertGreater(observed["terminal_gateway_observed_at"], pending["gateway_timeout_conflict_observed_at"])
            accept["recovery_digest"] = observed["recovery_digest"]
            if recorded:
                live["phase"] = "vipps_waiting"
                self.assertEqual(reconcile_outcome()[0], 1)
                latest = self.state()
                pending = latest["native_meny_checkout"]
                waiting = pending["phone"]["unattributed_waiting_observed_at"]
                self.assertNotIn("unknown_review", pending)
                self.assertEqual(recover({**check, "recorded_timeout": True})[0], 1)
                pending["quote"]["delivery"]["end_at"] = retired
                journal.write_text(json.dumps(latest))
                live["phase"] = "shop_readback"
                shop_review = {key: value for key, value in check.items() if key not in {"observation_tab_id", "recorded_timeout"}}
                code, blocked = self.run_session("recover-expired-checkout", {"request_id": str(uuid.uuid4()), "request": shop_review}, ordinary)
                self.assertEqual(code, 1, blocked)
                self.assertIn("original checkout has an open payment", blocked["error"])
                rebind = {"tab_id": observation_tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                          "checkout_recovery": ref["checkout_id"], "original_payment_closed": True}
                before = len(self.frames)
                self.assertEqual(self.run_session("recover-checkout-tab", rebind)[0], 1)
                self.assertEqual(len(self.frames), before)
                self.assertIsNotNone(self.state()["pending_checkout"])
                code, settled = recover(live_check)
                self.assertEqual(code, 0, settled)
                observed = settled["result"]["unknown_review"]
                self.assertGreater(observed["terminal_gateway_observed_at"], waiting)
                self.assertIs(observed["phone_permit_issued"], False)
                accept["recovery_digest"] = observed["recovery_digest"]
                freshness["gateway_tab_retired"] = True
                timeout = self.state()["native_meny_checkout"]["gateway_timeout"]
        self.quantity = 2
        self.assertEqual(recover(accept)[0], 1)
        self.quantity = 1
        if recorded:
            live["history"].insert(0, "123459")
            self.quantity = 0
            self.assertEqual(recover(accept)[0], 1)
            code, after_delivery = recover(check)
            self.assertEqual(code, 0, after_delivery)
            observed = after_delivery["result"]["unknown_review"]
            self.assertEqual((observed["delivery_window_ended"], observed["candidate_count"], observed["cart_scope"]),
                             (True, 1, "empty_ordinary_cart"))
            accept["recovery_digest"] = observed["recovery_digest"]
            live["history"][0] = "123460"
            self.assertEqual(recover(accept)[0], 1)
            live["history"][0] = "123459"
        freshness["timeout_message"] = "Oh no, your payment timed out."
        if not retained and not with_phone and not recorded:
            freshness["gateway_tab_retired"] = True
            accept["recorded_timeout"] = True
        code, accepted = recover(accept)
        self.assertEqual(code, 0, accepted)
        self.assertEqual(accepted["result"]["status"], "checkout_archived_unknown")
        self.assertFalse(accepted["result"]["replay_authorized"])
        self.assertNotIn("order_id", accepted["result"])
        self.assertIsNone(self.state()["pending_checkout"])
        if recorded:
            saved = self.state()["native_meny_unknown_receipts"]["native_meny_checkout"][ref["checkout_id"]]
            self.assertEqual(saved["gateway_timeout"], timeout)
            self.assertGreater(saved["recovery_accepted_at"], observed["observed_at"])
            self.assertEqual(recover(accept)[1]["result"]["observation_scope"], "historical")
        if retained:
            saved = self.state()["native_meny_unknown_receipts"]["native_meny_checkout"][ref["checkout_id"]]
            self.assertEqual(saved["retained_transition_trace"], observed["retained_transition_trace"])
            self.assertNotIn("gateway_transition_observed_at", saved)
            self.assertNotIn("phone", saved)
        self.assertEqual(self.call(submit, host=ordinary)[0], 1)
        self.assertEqual(self.call(phone, host=ordinary)[0], 1)
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, int(with_phone and not stopped_phone)))
        self.quantity = 0
        new_edit, _, edit_host = self.meny_edit_host()
        self.assertEqual(self.call(new_edit, host=edit_host)[0], 0)
        before = len(self.frames)
        code, historical = self.call({**ref, "action": "reconcile_native"}, host=ordinary)
        self.assertEqual(code, 0, historical)
        self.assertEqual(historical["result"]["observation_scope"], "historical")
        self.assertEqual(len(self.frames), before)

    def test_native_meny_checkout_resumes_original_verified_gateway_after_lost_acknowledgement(self):
        live, host = self.native_checkout_host()
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        live["lose_merchant"] = True
        self.assertEqual(self.call(submit, host=host)[0], 1)
        state_path = self.root / "state/state.json"
        state = self.state()
        retired = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        state["native_meny_checkout"]["merchant"].update(emitted_at=retired, expires_at=retired)
        state_path.write_text(json.dumps(state))
        phone = {**ref, "action": "request_vipps"}
        self.assertEqual(self.call(phone, host=host)[0], 1)  # Unknown gateway cannot extend the original admission.
        self.assertEqual(self.call({**ref, "action": "reconcile_native"}, host=host)[0], 0)
        live["wrong_gateway"] = True
        self.assertEqual(self.call(phone, host=host)[0], 1)
        live["wrong_gateway"] = False
        state = self.state()
        hold = state["native_meny_checkout"]["hold_expires_at"]
        state["native_meny_checkout"]["hold_expires_at"] = retired
        state_path.write_text(json.dumps(state))
        self.assertEqual(self.call(phone, host=host)[0], 1)
        state["native_meny_checkout"]["hold_expires_at"] = hold
        state_path.write_text(json.dumps(state))
        self.assertEqual(self.call(phone, host=host)[0], 0)
        self.assertEqual(self.call(phone, host=host)[0], 1)
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 1))

    def test_native_meny_unknown_review_keeps_real_confirmation_and_refuses_legacy_or_open_phone(self):
        live, host = self.native_checkout_host()
        review = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)[1]["result"]
        ref = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        submit = {**ref, "action": "submit_native", "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        self.assertEqual(self.call(submit, host=host)[0], 0)
        self.assertEqual(self.call({**ref, "action": "request_vipps"}, host=host)[0], 0)
        state = self.state()
        record = state["native_meny_checkout"]
        old = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        record["quote"]["delivery"]["end_at"] = record["expires_at"] = record["hold_expires_at"] = old
        record["merchant"]["expires_at"] = old
        (self.root / "state/state.json").write_text(json.dumps(state))
        inspect = {**ref, "review_digest": review["review_digest"], "action": "review_unknown"}
        before = len(self.frames)
        self.assertEqual(self.call(inspect, host=host)[0], 1)
        record["phone"]["expires_at"] = old
        digest = record["merchant"].pop("original_cart_sha256")
        (self.root / "state/state.json").write_text(json.dumps(state))
        self.assertEqual(self.call(inspect, host=host)[0], 1)
        self.assertEqual(len(self.frames), before)
        record["merchant"]["original_cart_sha256"] = digest
        (self.root / "state/state.json").write_text(json.dumps(state))
        live["phase"] = "shop_readback"
        code, observed = self.call(inspect, host=host)
        self.assertEqual(code, 0, observed)
        live["phase"] = "merchant_confirmed"
        accept = {**inspect, "action": "accept_unknown", "recovery_digest": observed["result"]["unknown_review"]["recovery_digest"],
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "no_payment_or_submission_pending": True}
        code, linked = self.call(accept, host=host)
        self.assertEqual(code, 0, linked)
        self.assertEqual(linked["result"]["order_id"], live["order_id"])
        self.assertEqual(linked["result"]["status"], "checkout_pending")
        self.assertEqual(linked["result"]["next_action"], "reconcile_native")
        self.assertIsNotNone(self.state()["pending_checkout"])
        self.assertEqual(self.call({**ref, "action": "reconcile_native"}, host=host)[1]["result"]["status"], "checkout_confirmed")
        self.assertEqual((live["merchant_clicks"], live["phone_clicks"]), (1, 1))

    def test_delivery_lost_reply_reconciles_same_selection_after_restart(self):
        reference, live, host = self.protected_delivery_host(lose_reply=True, altered_address=True)
        code, prepared = self.call({"operation": "delivery", "action": "prepare", "slot_ref": reference}, host=host)
        self.assertEqual(code, 0, prepared)
        review = prepared["result"]
        review_ref = {key: review[key] for key in ("review_id", "review_digest")}
        command = {"operation": "delivery", "action": "select", "reservation_approved": True, **review_ref}
        live["changed"] = True
        code, drifted = self.call(command, host=host)
        self.assertEqual(code, 1, drifted)
        self.assertIn("address, cart or calendar offer changed", drifted["error"])
        self.assertEqual(live["writes"], 0)
        live["changed"] = False
        code, lost = self.call(command, host=host)
        self.assertEqual(code, 1, lost)
        self.assertEqual(live["writes"], 1)
        before = len(self.frames)
        for request in (command, self.ensure(), {"operation": "checkout", "action": "prepare"}):
            code, refused = self.call(request, host=host)
            self.assertEqual(code, 1, refused)
        self.assertEqual(len(self.frames), before)
        pending = self.state()
        pending["native_delivery_selection"]["dispatch_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(pending))
        code, ending = self.call({"operation": "delivery", "action": "reconcile", **review_ref}, host=host)
        self.assertEqual(code, 0, ending)
        self.assertEqual(ending["result"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(live["writes"], 1)

    def test_retired_tab_can_only_reconcile_the_original_delivery(self):
        reference, live, host = self.protected_delivery_host(lose_reply=True)
        code, review = self.call({"operation": "delivery", "action": "prepare", "slot_ref": reference}, host=host)
        self.assertEqual(code, 0, review)
        review_ref = {key: review["result"][key] for key in ("review_id", "review_digest")}
        code, lost = self.call({"operation": "delivery", "action": "select", "reservation_approved": True,
                                **review_ref}, host=host)
        self.assertEqual(code, 1, lost)
        before = len(self.frames)
        tab = "synthetic-observation-tab"
        rebind = {"tab_id": tab, "previous_tab_id": self.binding["tab_id"], "original_tab_retired": True,
                  "delivery_recovery": review_ref}
        code, stopped = self.run_session("rebind-tab", rebind)
        self.assertEqual(code, 1, stopped)
        self.assertIn("original expired", stopped["error"])
        self.assertEqual(len(self.frames), before)
        pending = self.state()
        pending["native_delivery_selection"]["dispatch_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(pending))

        def replacement(frame):
            operation = frame["operation"]
            self.assertEqual(frame["effect"], "read")
            if operation in ("verify_observation_context", "get_cart"):
                return self.replacement_observation_host(frame)
            reply = host(frame)
            return {**reply, "browser_binding": frame["browser_binding"], "result": {
                "verified_context": {**{key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")},
                                     "account_verified_before_and_after": True}, "observation": reply["result"]}}

        code, settled = self.run_session("rebind-tab", rebind, replacement)
        self.assertEqual(code, 0, settled)
        self.assertEqual(settled["result"]["delivery_recovery"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(self.state()["native_tab_rebind"]["tab_id"], tab)
        self.assertEqual(live["writes"], 1)
        changed = self.state()
        changed.pop("native_delivery_selection")
        (self.root / "state/state.json").write_text(json.dumps(changed))
        code, original = self.run_session("rebind-tab", rebind)
        self.assertEqual(code, 0, original)
        self.assertEqual(original["result"]["delivery_recovery"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(original["result"]["delivery_recovery"]["observation_scope"], "historical")
        code, conflict = self.run_session("rebind-tab", {**rebind, "delivery_recovery": {**review_ref, "review_id": str(uuid.uuid4())}})
        self.assertEqual(code, 1, conflict)

    def test_owner_can_reconcile_an_expired_dispatch_on_an_explicitly_empty_picker(self):
        reference, live, host = self.protected_delivery_host(lose_reply=True, altered_address=True)
        code, review = self.call({"operation": "delivery", "action": "prepare", "slot_ref": reference}, host=host)
        self.assertEqual(code, 0, review)
        review_ref = {key: review["result"][key] for key in ("review_id", "review_digest")}
        code, lost = self.call({"operation": "delivery", "action": "select", "reservation_approved": True,
                                **review_ref}, host=host)
        self.assertEqual(code, 1, lost)
        started = self.state()
        started["native_delivery_selection"]["dispatch_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(started))
        accept = {"operation": "delivery", "action": "accept_current", "owner_accepted_unknown": True,
                  "original_executor_stopped": True, **review_ref}
        live.update(selected=False, empty_calendar="unverified")
        code, blocked = self.call(accept, host=host)
        self.assertEqual(code, 1, blocked)
        self.assertEqual(self.state()["native_delivery_selection"]["status"], "dispatching")
        live["empty_calendar"] = "verified"
        live["changed"] = True
        account_reads = 0

        def swapped_account(frame):
            nonlocal account_reads
            reply = host(frame)
            if frame["operation"] == "verify_observation_context":
                account_reads += 1
                if account_reads == 2:
                    reply["result"]["account_sha256"] = "f" * 64
            return reply

        code, refused = self.call(accept, host=swapped_account)
        self.assertEqual(code, 1, refused)
        self.assertIn("original MENY account", refused["error"])
        self.assertEqual(account_reads, 2)
        self.assertEqual(self.state()["native_delivery_selection"]["status"], "dispatching")
        code, ending = self.call(accept, host=host)
        self.assertEqual(code, 0, ending)
        self.assertEqual(ending["result"]["status"], "delivery_archived_unknown")
        self.assertTrue(ending["result"]["observed_address_changed"])
        self.assertIsNone(ending["result"]["observed_current_slot_ref"])
        self.assertEqual(ending["result"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(live["writes"], 1)

    def test_meny_order_handoff_checks_the_exact_eligible_receipt(self):
        expected = "123456"

        def host(frame):
            self.assertEqual(frame["effect"], "read")
            self.assertEqual(frame["operation"], "review_order_change")
            return {"reply_to": frame["call_id"], "browser_binding": self.binding, "observed_at": datetime.now(timezone.utc).isoformat(),
                    "result": {"source_origin": "https://meny.no", "source_path": f"/trumf-profil/nettbutikk/bestilling/{expected}",
                               "source_query_keys": [], "source_hash": "",
                               "order_number": expected, "exact_order": True, "authenticated": True,
                               "archived": False, "available_changes": ["items"]}}

        check = {"operation": "orders", "action": "change_handoff", "order_id": expected}
        code, good = self.call(check, host=host)
        self.assertEqual(code, 0, good)
        self.assertEqual(good["result"]["status"], "owner_order_change_ready")
        self.assertFalse(good["result"]["dispatch"])
        code, wrong = self.call({**check, "order_id": "123459"}, host=host)
        self.assertEqual(code, 1, wrong)

    def meny_edit_host(self, change_kind="addition"):
        order_id = "123456"
        day = (datetime.now(ZoneInfo("Europe/Oslo")) + timedelta(days=3)).date()
        weekdays = ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag")
        months = ("januar", "februar", "mars", "april", "mai", "juni", "juli", "august", "september", "oktober", "november", "desember")
        display = f"{weekdays[day.weekday()]} {day.day}. {months[day.month - 1]} kl. 08:00-12:00"
        receipt_display = f"{weekdays[day.weekday()]} {day.day}. {months[day.month - 1][:3]}. kl. 08:00 - 12:00"
        original = {"url": f"https://meny.no/trumf-profil/nettbutikk/bestilling/{order_id}",
                    "order_number": order_id, "authenticated": True, "account_sha256": self.binding["account_sha256"],
                    "edit_code_sha256": "c" * 64, "address_sha256": "d" * 64,
                    "slot_ref": f"meny:{day.isoformat()}T08:00/12:00", "delivery_display": receipt_display,
                    "reservation_ore": 12800, "product_subtotal_ore": 2000, "status": "editable", "items_complete": True,
                    "item_count": 1, "items": [{"identity": "Synthetic oats 500 g", "quantity": 1}]}
        addition = {"product_id": EDIT_PRODUCT, "identity": "Synthetic pasta 500 g", "quantity": 1}
        draft = {**{key: original[key] for key in ("authenticated", "account_sha256", "edit_code_sha256", "address_sha256", "slot_ref")},
                 "url": "https://meny.no/kassen", "ordinary_cart": False, "abort_available": True,
                 "submit_label": "Send oppdatering", "items_complete": True, "item_count": 2,
                 "items": [{**original["items"][0], "product_id": PRODUCT, "unit_price_ore": 2000},
                           {**addition, "unit_price_ore": 1690}],
                 "payment": {"ready": True, "authenticated": True, "vipps_checked": True, "home_delivery": True,
                             "submit_enabled": True, "submit_controls": 1, "total": 144.90, "delivery": display,
                             "price_rows": [False, [["product_subtotal", 3690], ["delivery_price", 4900],
                                                    ["picking_fee", 5900], ["reserved_total", 14490]]]}}
        ready = {"status": "ready_for_readback", "origin": "https://meny.no", "path": "/kassen",
                 "order_id": None, "reservation_ore": None}
        live = {"original": original, "draft": draft, "handoff": ready, "ready": ready,
                "cutoff": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "lose_receipt": False}
        change = addition
        if change_kind == "reduction":
            original.update(items=[*original["items"], {key: addition[key] for key in ("identity", "quantity")}],
                            item_count=2, reservation_ore=14490, product_subtotal_ore=3690)
            change = {**addition, "quantity": 0}
            live["reduction_target"] = {**{key: original[key] for key in ("authenticated", "account_sha256", "edit_code_sha256")},
                                        **addition, "order_id": order_id, "url": "https://meny.no/varer", "ordinary_cart": False}
        if change_kind != "addition":
            draft.update(item_count=1, items=draft["items"][:1])
            draft["payment"]["total"] = 128.00
            draft["payment"]["price_rows"][1][0][1] = 2000
            draft["payment"]["price_rows"][1][-1][1] = 12800
        if change_kind == "delivery_change":
            target = day + timedelta(days=1)
            change = {"slot_ref": f"meny:{target.isoformat()}T08:00/12:00"}
            draft.update(**change, hold_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat())
            draft["payment"]["delivery"] = f"{weekdays[target.weekday()]} {target.day}. {months[target.month - 1]} kl. 08:00-12:00"

        def host(frame):
            self.assertEqual(frame["effect"], "read")
            self.assertEqual(frame["browser_binding"], self.binding)
            operation = frame["operation"]
            if operation == "verify_observation_context":
                response = {key: self.binding[key] for key in ("account_sha256", "cart_context_sha256")}
                response.update(authenticated=True, new_cart=True)
            elif operation == "get_cart":
                response = self.snapshot()
            elif operation == "read_edit_receipt":
                phase = frame["arguments"]["phase"]
                self.assertEqual(frame["arguments"]["order_id"], order_id)
                if live["lose_receipt"]:
                    return None
                response = dict(live["original"])
                if response["status"] == "cancelled":
                    response = {key: response[key] for key in ("url", "order_number", "authenticated", "account_sha256", "status")}
                if phase in ("original", "approval"):
                    response["cutoff_at"] = live["cutoff"]
                if phase == "approval":
                    response.update(receipt_tab_id="same-browser-read-tab", receipt_browser_id=self.binding["browser_id"])
                if phase in ("discarded", "closed_outcome") and response["status"] != "cancelled":
                    response.update(original_handoff_ended=live.get("handoff_ended", True),
                                    no_payment_pending=live.get("no_payment_pending", True))
            elif operation == "review_edit_checkout":
                self.assertEqual(frame["arguments"]["order_id"], order_id)
                self.assertEqual(frame["arguments"][change_kind], change)
                response = live["draft"]
            elif operation == "read_meny_reduction_target":
                self.assertEqual(frame["arguments"]["product_id"], change["product_id"])
                response = live["reduction_target"]
            else:
                self.assertEqual(operation, "observe_edit_handoff")
                response = live["handoff"]
            return {"reply_to": frame["call_id"], "browser_binding": self.binding,
                    "observed_at": datetime.now(timezone.utc).isoformat(), "result": response}

        begin = {"operation": "orders", "action": "change_begin", "order_id": order_id, change_kind: change}
        return begin, live, host

    def begin_meny_edit(self, *, original_subtotal=2000):
        begin, live, host = self.meny_edit_host()
        live["original"]["product_subtotal_ore"] = original_subtotal
        code, started = self.call(begin, host=host)
        self.assertEqual(code, 0, started)
        request = {"operation": "orders", "edit_id": started["result"]["edit_id"]}
        code, reviewed = self.call({**request, "action": "change_review"}, host=host)
        self.assertEqual(code, 0, reviewed)
        return request, reviewed["result"], live, host

    def approve_meny_edit(self, request, review, host, *, command_id=None):
        return self.call({**request, "action": "change_approve", "review_id": review["review_id"],
                          "review_digest": review["review_digest"], "approved_reservation_ore": review["quote"]["reservation_ore"]},
                         command_id=command_id, host=host)

    def test_meny_edit_reduction_binds_exact_path_before_removal_and_verifies_remaining_packages(self):
        begin, live, host = self.meny_edit_host("reduction")
        code, started = self.call(begin, host=host)
        self.assertEqual(code, 0, started)
        request = {"operation": "orders", "edit_id": started["result"]["edit_id"]}
        review = {**request, "action": "change_review"}
        seen = len(self.frames)
        self.assertEqual(self.call(review, host=host)[0], 1)
        self.assertEqual(len(self.frames), seen)
        bind = {**request, "action": "change_bind_reduction"}
        live["reduction_target"]["product_id"] = PRODUCT
        self.assertEqual(self.call(bind, host=host)[0], 1)
        live["reduction_target"]["product_id"] = EDIT_PRODUCT
        self.assertEqual(self.call(bind, host=host)[0], 0)
        live["draft"]["items"][0]["product_id"] = EDIT_PRODUCT
        self.assertEqual(self.call(review, host=host)[0], 1)
        live["draft"]["items"][0]["product_id"] = PRODUCT
        code, quoted = self.call(review, host=host)
        self.assertEqual(code, 0, quoted)
        code, approved = self.approve_meny_edit(request, quoted["result"], host)
        self.assertEqual(code, 0, approved)
        read = {**request, "action": "change_reconcile"}
        code, unchanged = self.call(read, host=host)
        self.assertEqual(code, 0, unchanged)
        self.assertFalse(unchanged["result"]["observed"])
        original = live["original"]
        original.update(items=original["items"][:1], item_count=1, reservation_ore=12800, product_subtotal_ore=2000)
        code, observed = self.call(read, host=host)
        self.assertEqual(code, 0, observed)
        self.assertTrue(observed["result"]["observed"])

    def test_meny_edit_delivery_move_needs_live_target_hold_and_actual_new_window(self):
        begin, live, review_host = self.meny_edit_host("delivery_change")
        original_order_id = begin["order_id"]
        dispatches = []

        def host(frame):
            if frame["operation"] == "submit_meny_edit":
                dispatches.append(frame["call_id"])
                current = self.state()
                self.assertEqual(current["order_change"]["edit_id"], frame["arguments"]["edit_id"])
                self.assertEqual(current["pending_checkout"]["native_meny_payment"], frame["arguments"]["edit_id"])
                return self.native_payment_reply(frame, {"dispatched": True})
            if frame["operation"] == "observe_meny_payment_outcome":
                return self.native_payment_reply(frame, {"status": "merchant_confirmed", "origin": "https://meny.no",
                    "path": "/kassen/bekreftelse", "account_sha256": self.binding["account_sha256"], "authenticated": True,
                    "order_id": original_order_id, "confirmation_visible": True, "no_payment_pending": True,
                    "merchant_call_id": dispatches[-1], "original_return_observed": True, "visible_update_ack": True})
            return review_host(frame)

        code, started = self.call(begin, host=host)
        self.assertEqual(code, 0, started)
        request = {"operation": "orders", "edit_id": started["result"]["edit_id"]}
        review = {**request, "action": "change_review"}
        hold = live["draft"].pop("hold_expires_at")
        self.assertEqual(self.call(review, host=host)[0], 1)
        live["draft"]["hold_expires_at"] = hold
        code, quoted = self.call(review, host=host)
        self.assertEqual(code, 0, quoted)
        self.assertEqual(quoted["result"]["quote"]["target_slot_ref"], begin["delivery_change"]["slot_ref"])
        quote = quoted["result"]
        submit = {**request, "action": "change_submit", "review_id": quote["review_id"], "review_digest": quote["review_digest"],
                  "approved_reservation_ore": quote["quote"]["reservation_ore"]}
        live["draft"]["hold_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(dispatches, [])
        live["draft"]["hold_expires_at"] = hold
        code, approved = self.call(submit, host=host)
        self.assertEqual(code, 0, approved)
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(len(dispatches), 1)
        read = {**request, "action": "change_reconcile"}
        code, unchanged = self.call(read, host=host)
        self.assertEqual(code, 0, unchanged)
        self.assertFalse(unchanged["result"]["delivery_match"])
        live["original"].update(slot_ref=begin["delivery_change"]["slot_ref"],
                                delivery_display=live["draft"]["payment"]["delivery"])
        code, observed = self.call(read, host=host)
        self.assertEqual(code, 0, observed)
        self.assertEqual(observed["result"]["status"], "edit_observed")
        self.assertIsNone(self.state()["order_change"])
        self.assertIsNone(self.state()["pending_checkout"])

    def native_meny_edit_payment_host(self, edit_id, live, owner_host):
        live.update(payment_phase="waiting", payment_actions=[])

        def host(frame):
            action = frame["operation"]
            if action == "submit_meny_edit":
                self.assertEqual(frame["arguments"]["control"], "Send oppdatering")
                self.assertEqual(frame["arguments"]["edit_id"], edit_id)
                state = self.state()
                self.assertEqual(state["native_meny_edit"]["merchant"]["call_id"], frame["call_id"])
                self.assertEqual(state["pending_checkout"]["native_meny_payment"], edit_id)
                live["payment_actions"].append(action)
                result = {"dispatched": True}
            elif action == "observe_meny_vipps_form":
                result = {"origin": "https://api.vipps.no",
                          "path": "/dwo-api-application/v1/deeplink/vippsgateway", "location_sha256": "e" * 64,
                          "official_url_verified": True, "direct_transition": True, "merchant": "MENY", "currency": "NOK",
                          "merchant_call_id": frame["arguments"]["merchant_call_id"],
                          "amounts_ore": [1690], "recipient_verified": True, "remember_selected": False,
                          "request_sent": False, "control": {"label": "Next", "enabled": True, "count": 1}}
            elif action == "send_meny_vipps_request":
                self.assertEqual(frame["arguments"]["amount_ore"], 1690)
                live["payment_actions"].append(action)
                result = {"dispatched": True}
            elif action == "observe_meny_payment_outcome":
                if live["payment_phase"] == "waiting":
                    result = {"status": "vipps_waiting", "origin": "https://api.vipps.no",
                              "path": "/dwo-api-application/v1/deeplink/vippsgateway", "location_sha256": "e" * 64,
                              "amount_ore": 1690, "recipient_verified": True,
                              "merchant_call_id": frame["arguments"]["merchant_call_id"]}
                else:
                    result = {"status": "merchant_confirmed", "origin": "https://meny.no", "path": "/kassen/bekreftelse",
                              "account_sha256": self.binding["account_sha256"], "authenticated": True,
                              "order_id": live["original"]["order_number"], "confirmation_visible": True,
                              "no_payment_pending": True, "original_return_observed": True, "visible_update_ack": True,
                              "merchant_call_id": frame["arguments"]["merchant_call_id"]}
            else:
                return owner_host(frame)
            return self.native_payment_reply(frame, result)

        return host

    def test_native_meny_checkout_edit_and_cancel_share_one_order(self):
        def run(request, host, *, identifier=None):
            code, reply = self.call(request, identifier, host)
            self.assertEqual(code, 0, reply)
            return reply["result"]

        def expect_guard(request, expected_error, host):
            state, count = self.state(), len(self.frames)
            code, reply = self.call(request, host=host)
            self.assertEqual((code, reply.get("error")), (1, expected_error))
            self.assertEqual(self.state(), state)
            self.assertEqual(len(self.frames), count)

        begin, edit_live, edit_reader = self.meny_edit_host()
        order_id = begin["order_id"]
        purchase_live, purchase_host = self.native_checkout_host()
        purchase_live.update(order_id=order_id, history=[])
        review = run({"operation": "checkout", "action": "prepare_native"}, purchase_host)
        checkout = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        quote = review["quote"]
        self.assertEqual(quote["reservation_ore"], 6900)
        submitted = run({**checkout, "action": "submit_native", "review_digest": review["review_digest"],
                         "approved_reservation_ore": quote["reservation_ore"]}, purchase_host)
        self.assertEqual(submitted["merchant_dispatch"]["status"], "click_acknowledged")
        sent = run({**checkout, "action": "request_vipps"}, purchase_host)
        self.assertEqual(sent["vipps_dispatch"]["status"], "click_acknowledged")
        waiting = run({**checkout, "action": "reconcile_native"}, purchase_host)
        self.assertEqual(waiting["status"], "checkout_pending")
        self.assertTrue(waiting["vipps_request_observed"])
        self.assertIsNotNone(self.state()["pending_checkout"])
        expect_guard(begin, "reconcile the original MENY operation before working on an order edit", edit_reader)

        purchase_live.update(phase="merchant_confirmed", history=[order_id])
        purchased = run({**checkout, "action": "reconcile_native"}, purchase_host)
        self.assertEqual((purchased["status"], purchased["order_id"]), ("checkout_confirmed", order_id))
        order_id = purchased["order_id"]
        self.assertIsNone(self.state()["pending_checkout"])
        self.quantity = 0  # The synthetic retailer clears the ordinary cart after purchase.

        # Carry the same receipt, window, and prices into the synthetic order edit.
        original, draft = edit_live["original"], edit_live["draft"]
        products = [{key: line[key] for key in ("identity", "quantity")} for line in quote["items"].values()]
        self.assertEqual(products, [{"identity": "synthetic oats", "quantity": 1}])
        delivery_start = datetime.fromisoformat(quote["delivery"]["start_at"])
        edit_live["cutoff"] = (delivery_start - timedelta(hours=1)).isoformat()
        original.update(address_sha256=quote["address_sha256"], slot_ref=quote["delivery"]["slot_ref"],
                        delivery_display=purchase_live["display"], reservation_ore=quote["reservation_ore"],
                        product_subtotal_ore=quote["price_breakdown"]["product_subtotal_ore"], items=products)
        draft.update(address_sha256=original["address_sha256"], slot_ref=original["slot_ref"])
        draft["items"][0].update(products[0])
        increment, amended_total = 1690, 8590
        self.assertEqual(draft["items"][1]["unit_price_ore"], increment)
        rows = [[label, amount + increment if label in {"product_subtotal", "reserved_total"} else amount]
                for label, amount in quote["price_rows"]]
        draft["payment"].update(delivery=purchase_live["display"], total=amended_total / 100,
                                price_rows=[False, rows])

        def edited_order(frame):
            reply = self.canonical_order_layout_host(frame)
            quantity = sum(line["quantity"] for line in original["items"])
            amounts = {"Sum varer": f"{original['product_subtotal_ore'] / 100:.2f} kr".replace(".", ","),
                       "Reservert beløp": f"{original['reservation_ore'] / 100:.2f} kr".replace(".", ",")}
            reply["result"].update(delivery_display=original["delivery_display"], amounts=amounts,
                                   item_heading=f"Bestilte varer ({quantity})", item_count=quantity,
                                   products=[{"name": line["identity"], "quantity": line["quantity"]}
                                             for line in original["items"]])
            return reply

        cancel_host = self.native_meny_cancellation_host(eventual="Bestillingen er kansellert", order_reader=edited_order)
        cancel_request = {"operation": "orders", "action": "cancel_prepare", "order_id": order_id}
        edit_id = str(uuid.uuid4())
        started = run({**begin, "order_id": order_id}, edit_reader, identifier=edit_id)
        self.assertEqual((started["edit_id"], started["order_id"]), (edit_id, order_id))
        edit_host = self.native_meny_edit_payment_host(edit_id, edit_live, edit_reader)
        edit = {"operation": "orders", "edit_id": edit_id}
        reviewed = run({**edit, "action": "change_review"}, edit_host)
        self.assertEqual(reviewed["quote"]["reservation_ore"], amended_total)
        submitted = run({**edit, "action": "change_submit", "review_id": reviewed["review_id"],
                         "review_digest": reviewed["review_digest"], "approved_reservation_ore": amended_total}, edit_host)
        self.assertEqual(submitted["merchant_dispatch"]["status"], "click_acknowledged")
        sent = run({**edit, "action": "change_request_vipps", "approved_phone_amount_ore": increment,
                    "amount_scope": "increase"}, edit_host)
        self.assertEqual(sent["vipps_dispatch"]["status"], "click_acknowledged")
        waiting = run({**edit, "action": "change_reconcile"}, edit_host)
        self.assertEqual(waiting["status"], "edit_native_pending")
        self.assertTrue(waiting["vipps_request_observed"])
        self.assertEqual(self.state()["pending_checkout"]["native_meny_payment"], edit["edit_id"])
        expect_guard(cancel_request, "resolve the original MENY cart, delivery, checkout or edit before cancellation", cancel_host)

        edit_live["payment_phase"] = "confirmed"
        original.update(items=[{key: line[key] for key in ("identity", "quantity")} for line in draft["items"]],
                        item_count=2, reservation_ore=amended_total,
                        product_subtotal_ore=original["product_subtotal_ore"] + increment)
        edited = run({**edit, "action": "change_reconcile"}, edit_host)
        self.assertEqual((edited["status"], edited["order_id"]), ("edit_observed", order_id))
        self.assertTrue(edited["original_confirmation_seen"])
        self.assertTrue(edited["observed"])
        self.assertEqual(edited["receipt_product_subtotal_ore"], 3690)
        self.assertIsNone(self.state()["pending_checkout"])

        preview = run(cancel_request, cancel_host)
        self.assertTrue(preview["confirmation_required"])
        visible_order = preview["order"]
        self.assertEqual(visible_order["order_number"], order_id)
        self.assertEqual(visible_order["amount_displays"], {"Sum varer": "36,90 kr", "Reservert beløp": "85,90 kr"})
        self.assertEqual(visible_order["products"], [{"name": "synthetic oats", "quantity": 1},
                                                     {"name": "Synthetic pasta 500 g", "quantity": 1}])
        cancel = {**cancel_request, "action": "cancel_confirm", "confirmation_id": preview["confirmation_id"]}
        cancelled = run(cancel, cancel_host)
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(cancelled["order_id"], order_id)
        observed = run({"operation": "orders", "action": "get", "order_id": order_id}, cancel_host)
        self.assertEqual(observed["tracking"]["order_id"], order_id)
        self.assertEqual(observed["tracking"]["status"], "cancelled")
        for guard in ("pending_checkout", "order_change", "pending_cancellation"):
            self.assertIsNone(self.state()[guard])
        expected = [("submit_meny_checkout", "merchant_submission"), ("send_meny_vipps_request", "vipps_phone_request"),
                    ("submit_meny_edit", "merchant_submission"), ("send_meny_vipps_request", "vipps_phone_request"),
                    ("confirm_meny_cancellation", "order_cancellation")]
        operations = {operation for operation, _ in expected}
        effects = {effect for _, effect in expected}
        writes = [frame for frame in self.frames if frame["operation"] in operations or frame["effect"] in effects]
        self.assertEqual([(frame["operation"], frame["effect"]) for frame in writes], expected)
        purchase_frame, purchase_phone, edit_frame, edit_phone, cancel_frame = writes
        self.assertEqual(purchase_frame["arguments"]["checkout_id"], checkout["checkout_id"])
        self.assertEqual((purchase_phone["arguments"]["attempt_id"], purchase_phone["arguments"]["amount_ore"]),
                         (checkout["checkout_id"], 6900))
        self.assertEqual((edit_frame["arguments"]["edit_id"], edit_frame["arguments"]["original"]["order_id"]),
                         (edit_id, order_id))
        self.assertEqual((edit_phone["arguments"]["attempt_id"], edit_phone["arguments"]["amount_ore"]), (edit_id, increment))
        self.assertEqual((cancel_frame["arguments"]["order"]["order_number"], cancel_frame["confirmation_id"]),
                         (order_id, cancel["confirmation_id"]))

    def test_native_meny_edit_uses_increment_and_preserves_the_original_until_receipt(self):
        request, review, live, owner_host = self.begin_meny_edit()
        host = self.native_meny_edit_payment_host(request["edit_id"], live, owner_host)
        submit = {**request, "action": "change_submit", "review_id": review["review_id"], "review_digest": review["review_digest"],
                  "approved_reservation_ore": review["quote"]["reservation_ore"]}
        code, pending = self.call(submit, host=host)
        self.assertEqual(code, 0, pending)
        self.assertEqual(pending["result"]["status"], "edit_native_pending")
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(self.call({**request, "action": "change_discard", "owner_confirmed_no_submit": True}, host=host)[0], 1)
        phone = {**request, "action": "change_request_vipps", "approved_phone_amount_ore": 1690, "amount_scope": "increase"}
        self.assertEqual(self.call(phone, host=host)[0], 0)
        self.assertEqual(self.call(phone, host=host)[0], 1)
        read = {**request, "action": "change_reconcile"}
        code, waiting = self.call(read, host=host)
        self.assertEqual(code, 0, waiting)
        self.assertTrue(waiting["result"]["vipps_request_observed"])
        live["payment_phase"] = "confirmed"
        live["original"].update(items=[{key: line[key] for key in ("identity", "quantity")} for line in live["draft"]["items"]],
                                item_count=2, reservation_ore=14490, product_subtotal_ore=3690)
        original_command = str(uuid.uuid4())
        code, confirmed = self.call(read, original_command, host)
        self.assertEqual(code, 0, confirmed)
        self.assertEqual(confirmed["result"]["status"], "edit_observed")
        self.assertTrue(confirmed["result"]["original_confirmation_seen"])
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual(live["payment_actions"], ["submit_meny_edit", "send_meny_vipps_request"])
        before = len(self.frames)
        code, historical = self.call(read, host=host)
        self.assertEqual(code, 0, historical)
        result = historical["result"]
        self.assertEqual(result["observation_scope"], "historical")
        self.assertTrue(result["original_confirmation_seen"])
        self.assertEqual(result["merchant_dispatch"], {"status": "click_acknowledged", "reviewed_control": "Send oppdatering"})
        self.assertEqual(result["vipps_dispatch"], {"status": "click_acknowledged", "reviewed_control": "Next"})

        # Older journals may retain a timestamp without the explicit update acknowledgement or control names.
        legacy = self.state()
        edit = legacy["native_meny_edit"]
        self.assertIn("confirmation_observed_at", edit)
        del edit["confirmation_visible_update"]
        del edit["merchant"]["reviewed_control"]
        del edit["phone"]["reviewed_control"]
        (self.root / "state/state.json").write_text(json.dumps(legacy))
        code, historical = self.call(read, host=host)
        self.assertEqual(code, 0, historical)
        self.assertFalse(historical["result"]["original_confirmation_seen"])
        for stage in ("merchant_dispatch", "vipps_dispatch"):
            self.assertEqual(historical["result"][stage], {"status": "click_acknowledged"})

        receipt_path = self.root / "calls" / original_command / "result.json"
        old_receipt = json.loads(receipt_path.read_bytes())
        for stage in ("merchant_dispatch", "vipps_dispatch"):
            del old_receipt["result"][stage]
        receipt_path.write_text(json.dumps(old_receipt))
        code, replayed = self.call(read, original_command, host)
        self.assertEqual(code, 0, replayed)
        self.assertEqual(replayed["result"], {**old_receipt["result"], "observation_scope": "historical", "dispatch": False})
        self.assertEqual(len(self.frames), before)

    def test_native_meny_dispatch_receipt_keeps_unrecognized_controls_private(self):
        from clients import dots_meny_payment

        receipt = dots_meny_payment.view({
            "edit_id": str(uuid.uuid4()),
            "merchant": {"call_id": str(uuid.uuid4()), "ending": ["unrecognized"], "reviewed_control": "Synthetic private text"},
            "phone": {"call_id": None, "ending": "dispatched", "reviewed_control": "Send oppdatering"},
        })
        self.assertEqual(receipt["merchant_dispatch"], {"status": "outcome_unknown"})
        self.assertEqual(receipt["vipps_dispatch"], {"status": "outcome_unknown"})
        self.assertFalse(receipt["merchant_click_acknowledged"])
        self.assertFalse(receipt["vipps_click_acknowledged"])
        for incomplete in ({"ending": "dispatched"}, {"call_id": "incomplete", "ending": "dispatched"}):
            with self.subTest(incomplete=incomplete):
                self.assertEqual(dots_meny_payment.dispatch_receipt(incomplete, ()), {"status": "outcome_unknown"})

        for partial in (None, [], False, "request_observed_at", {"unrecognized": True},
                        {"emitted_at": "synthetic"}, {"reviewed_control": "Next"}, {"request_observed_at": "synthetic"}):
            with self.subTest(partial=partial):
                result = dots_meny_payment.view({"merchant": partial, "phone": partial})
                self.assertEqual(result["merchant_dispatch"], {"status": "outcome_unknown"})
                self.assertEqual(result["vipps_dispatch"], {"status": "outcome_unknown"})
                self.assertFalse(result["vipps_request_observed"])
        seen = datetime.now(timezone.utc).isoformat()
        waiting_time = {"unattributed_waiting_observed_at": seen}
        waiting = {**waiting_time, "unattributed_waiting_location_sha256": "a" * 64}
        sent = {"location_sha256": "a" * 64, "amount_ore": 6900, "request_observed_at": seen}
        for observation in (waiting_time, waiting, sent, {**waiting_time, **sent}, {**waiting, **sent}):
            with self.subTest(observation=observation):
                result = dots_meny_payment.view({"merchant": observation, "phone": observation})
                self.assertEqual(result["merchant_dispatch"], {"status": "outcome_unknown"})
                self.assertEqual(result["vipps_dispatch"], {"status": "no_permit_recorded"})
                self.assertEqual(result["vipps_request_observed"], "request_observed_at" in observation)
        for invalid in ({key: None for key in sent}, {**sent, "amount_ore": True}, {**sent, "amount_ore": 0},
                        {**sent, "location_sha256": "truncated"}, {**sent, "request_observed_at": "invalid"},
                        {**sent, "request_observed_at": "2026-01-01T12:00:00"},
                        {**waiting, "unattributed_waiting_observed_at": None},
                        {**waiting, "unattributed_waiting_location_sha256": None}):
            with self.subTest(invalid=invalid):
                result = dots_meny_payment.view({"phone": invalid})
                self.assertEqual(result["vipps_dispatch"], {"status": "outcome_unknown"})
                self.assertFalse(result["vipps_request_observed"])

    def test_native_meny_edit_merchant_stop_can_hand_off_only_the_same_unexpired_review(self):
        request, review, live, read_host = self.begin_meny_edit()

        def host(frame):
            if frame["operation"] == "submit_meny_edit":
                self.assertEqual(frame["effect"], "merchant_submission")
                return self.native_payment_reply(frame, frame["stop_before_first_click_result"])
            return read_host(frame)

        approval = {**request, **{key: review[key] for key in ("review_id", "review_digest")},
                    "approved_reservation_ore": review["quote"]["reservation_ore"]}
        submit = {**approval, "action": "change_submit"}
        handoff = {**approval, "action": "change_approve"}
        reconcile = {**request, "action": "change_reconcile"}
        code, stopped = self.call(submit, host=host)
        self.assertEqual(code, 0, stopped)
        self.assertTrue(stopped["result"]["merchant_stopped_before_click"])
        self.assertFalse(stopped["result"]["merchant_click_acknowledged"])
        self.assertEqual(stopped["result"]["approval_expires_at"], review["expires_at"])
        before = len(self.frames)
        code, too_soon = self.call(handoff, host=host)
        self.assertEqual(code, 1, too_soon)
        self.assertIn("permit to expire", too_soon["error"])
        code, checked = self.call(reconcile, host=host)
        self.assertEqual(code, 0, checked)
        self.assertTrue(checked["result"]["merchant_stopped_before_click"])
        self.assertFalse(checked["result"]["observed"])
        self.assertEqual(len(self.frames), before)

        state_file = self.root / "state" / "state.json"
        saved = self.state()
        merchant = saved["native_meny_edit"]["merchant"]
        permit_ended = (datetime.fromisoformat(merchant["observed_at"]) + timedelta(microseconds=1)).isoformat()
        merchant["expires_at"] = permit_ended
        merchant["approval_expires_at"] = permit_ended
        state_file.write_text(json.dumps(saved))
        code, expired = self.call(handoff, host=host)
        self.assertEqual(code, 1, expired)
        self.assertIn("quote approval expired", expired["error"])
        self.assertEqual(self.state(), saved)
        self.assertEqual(len(self.frames), before)

        del merchant["approval_expires_at"]
        state_file.write_text(json.dumps(saved))
        code, legacy = self.call(handoff, host=host)
        self.assertEqual(code, 1, legacy)
        self.assertIn("discard this legacy stopped MENY draft", legacy["error"])
        self.assertEqual(self.state(), saved)
        self.assertEqual(len(self.frames), before)

        merchant["approval_expires_at"] = review["expires_at"]
        state_file.write_text(json.dumps(saved))
        prices = live["draft"]["payment"]["price_rows"][1]
        original_fees = prices[1:3]
        prices[1:3] = [["delivery_price", 5000], ["picking_fee", 5800]]
        code, drift = self.call(handoff, host=host)
        self.assertEqual(code, 1, drift)
        self.assertIn("quote changed", drift["error"])
        self.assertEqual(self.state(), saved)
        prices[1:3] = original_fees

        before = len(self.frames)
        command_id = str(uuid.uuid4())
        code, ready = self.call(handoff, command_id, host)
        self.assertEqual(code, 0, ready)
        self.assertEqual(ready["result"]["status"], "edit_owner_pending")
        self.assertTrue(ready["result"]["owner_handoff_ready"])
        self.assertNotIn("merchant_stopped_before_click", ready["result"])
        self.assertEqual(ready["result"]["expires_at"], review["expires_at"])
        self.assertEqual(self.state()["native_meny_edit"]["merchant"], merchant)
        self.assertIsNone(self.state()["pending_checkout"])
        result_path = self.root / "calls" / command_id / "result.json"
        stored = json.loads(result_path.read_text())
        stop_fields = ("merchant_stopped_before_click", "merchant_permit_expires_at", "approval_expires_at")
        stored["result"].update({field: stopped["result"][field] for field in stop_fields})
        result_path.write_text(json.dumps(stored))
        code, replayed = self.call(handoff, command_id, host)
        self.assertEqual(code, 0, replayed)
        self.assertFalse(replayed["result"]["owner_handoff_ready"])
        self.assertNotIn("next_control", replayed["result"])
        self.assertTrue(set(stop_fields).isdisjoint(replayed["result"]))
        self.assertEqual(self.call(handoff, host=host)[0], 1)
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual([frame["operation"] for frame in self.frames[before:]],
                         ["read_edit_receipt", "review_edit_checkout"])

        live["original"].update(items=[{key: line[key] for key in ("identity", "quantity")} for line in live["draft"]["items"]],
                                item_count=2, reservation_ore=14490, product_subtotal_ore=3690)
        code, completed = self.call(reconcile, host=host)
        self.assertEqual(code, 0, completed)
        self.assertEqual(completed["result"]["status"], "edit_observed")
        self.assertNotIn("merchant_stopped_before_click", completed["result"])
        self.assertFalse(completed["result"]["merchant_click_acknowledged"])
        self.assertFalse(completed["result"]["vipps_click_acknowledged"])
        self.assertEqual(completed["result"]["merchant_dispatch"],
                         {"status": "stopped_before_click", "reviewed_control": "Send oppdatering"})
        self.assertEqual(completed["result"]["vipps_dispatch"], {"status": "no_permit_recorded"})
        self.assertEqual([frame["effect"] for frame in self.frames if frame["effect"] != "read"], ["merchant_submission"])

    def test_native_meny_edit_archives_only_an_accepted_fresh_unchanged_original(self):
        request, review, live, original_host = self.begin_meny_edit()
        dispatches = []

        def host(frame):
            if frame["operation"] == "submit_meny_edit":
                dispatches.append(frame["call_id"])
                return None
            if frame["operation"] == "observe_meny_payment_outcome":
                return self.native_payment_reply(frame, {"status": "shop_readback", "origin": "https://meny.no",
                    "path": "/varer", "account_sha256": self.binding["account_sha256"], "authenticated": True,
                    "order_id": None, "confirmation_visible": False, "no_payment_pending": live["payment_closed"]})
            return original_host(frame)

        saved = self.state()
        state_path = self.root / "state/state.json"
        short_review = datetime.now(timezone.utc) + timedelta(seconds=40)
        saved["native_meny_edit"]["expires_at"] = short_review.isoformat()
        state_path.write_text(json.dumps(saved))
        submit = {**request, "action": "change_submit", "review_id": review["review_id"], "review_digest": review["review_digest"],
                  "approved_reservation_ore": review["quote"]["reservation_ore"]}
        self.assertEqual(self.call(submit, host=host)[0], 1)
        saved = self.state()
        pending = saved["native_meny_edit"]
        self.assertGreater(datetime.fromisoformat(pending["expires_at"]), short_review)
        preview = {**request, "action": "change_archive_unknown", "original_executor_stopped": True}
        before = len(self.frames)
        self.assertEqual(self.call(preview, host=host)[0], 1)
        self.assertEqual(len(self.frames), before)
        expired = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
        pending["merchant"].update(emitted_at=expired, expires_at=expired)
        state_path.write_text(json.dumps(saved))
        self.assertNotIn("phone", pending)
        live["payment_closed"] = True
        code, denied = self.call(preview, host=host)
        self.assertEqual(code, 1, denied)
        self.assertIn("delivery windows end", denied["error"])
        self.assertEqual(len(self.frames), before)
        live_original = dict(live["original"])
        pending["original"]["slot_ref"] = "meny:2024-11-01T08:00/12:00"
        live["original"].update(slot_ref=pending["original"]["slot_ref"], delivery_display="fredag 1. nov. kl. 08:00 - 12:00")
        state_path.write_text(json.dumps(saved))
        live["payment_closed"] = False
        self.assertEqual(self.call(preview, host=host)[0], 1)
        live["payment_closed"] = True
        code, reviewed = self.call(preview, host=host)
        self.assertEqual(code, 0, reviewed)
        self.assertTrue(reviewed["result"]["archive_acceptance_required"])
        evidence = reviewed["result"]["archive_review"]
        self.assertEqual(evidence["delivery_windows_ended_at"], "2024-11-01T11:00:00+00:00")
        self.assertNotIn("phone_stage_sha256", evidence)
        self.assertIsNotNone(self.state()["pending_checkout"])
        digest = reviewed["result"]["archive_review"]["digest"]
        acceptance = {**preview, "archive_digest": digest, "owner_accepted_unknown": True,
                      "owner_confirmed_no_pending_payment": True}
        stale = self.state()
        stale["native_meny_edit"]["archive_review"]["expires_at"] = expired
        state_path.write_text(json.dumps(stale))
        self.assertEqual(self.call(acceptance, host=host)[0], 1)
        code, refreshed = self.call(preview, host=host)
        self.assertEqual(code, 0, refreshed)
        self.assertNotEqual(refreshed["result"]["archive_review"]["digest"], digest)
        self.assertEqual(self.call(acceptance, host=host)[0], 1)
        acceptance["archive_digest"] = refreshed["result"]["archive_review"]["digest"]
        live["original"]["reservation_ore"] += 1
        self.assertEqual(self.call(acceptance, host=host)[0], 1)
        live["original"]["reservation_ore"] -= 1
        accepted_call = str(uuid.uuid4())
        code, finished = self.call(acceptance, accepted_call, host=host)
        self.assertEqual(code, 0, finished)
        self.assertEqual(finished["result"]["status"], "edit_archived_unknown")
        self.assertFalse(finished["result"]["observed"])
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertEqual(self.call(submit, host=host)[0], 1)
        self.assertEqual(len(dispatches), 1)
        (self.root / "calls" / accepted_call / "result.json").unlink()
        live["original"].update(live_original)
        next_edit = self.meny_edit_host()[0]
        code, next_draft = self.call(next_edit, host=host)
        self.assertEqual(code, 0, next_draft)
        self.assertNotEqual(next_draft["result"]["edit_id"], request["edit_id"])
        before = len(self.frames)
        code, history = self.call(acceptance, host=host)
        self.assertEqual(code, 0, history)
        self.assertEqual(history["result"]["status"], "edit_archived_unknown")
        self.assertEqual(history["result"]["observation_scope"], "historical")
        self.assertFalse(history["result"]["original_confirmation_seen"])
        for stage in ("merchant_dispatch", "vipps_dispatch"):
            self.assertEqual(history["result"][stage], finished["result"][stage])
        self.assertEqual(len(self.frames), before)

    def test_native_meny_edit_waiting_read_fences_an_independent_phone_request(self):
        request, review, _, review_host = self.begin_meny_edit()
        screen = {"status": "vipps_waiting", "origin": "https://api.vipps.no",
                  "path": "/dwo-api-application/v1/deeplink/vippsgateway", "location_sha256": "e" * 64,
                  "amount_ore": 1690, "recipient_verified": True}

        def host(frame):
            if frame["operation"] == "submit_meny_edit":
                return self.native_payment_reply(frame, {"dispatched": True})
            if frame["operation"] == "observe_meny_payment_outcome":
                return self.native_payment_reply(frame, {**screen, "merchant_call_id": frame["arguments"]["merchant_call_id"]})
            return review_host(frame)

        submit = {**request, "action": "change_submit", "review_id": review["review_id"], "review_digest": review["review_digest"],
                  "approved_reservation_ore": review["quote"]["reservation_ore"]}
        self.assertEqual(self.call(submit, host=host)[0], 0)
        state_path = self.root / "state/state.json"
        original = state_path.read_bytes()
        read = {**request, "action": "change_reconcile"}
        send = {**request, "action": "change_request_vipps", "amount_scope": "increase", "approved_phone_amount_ore": 1690}
        archive = {**request, "action": "change_archive_unknown", "original_executor_stopped": True}
        for source in ("unattributed", "original_form", "changed_form_amount", "unverified_recipient", "stopped_phone"):
            with self.subTest(source=source):
                state_path.write_bytes(original)
                screen.update(amount_ore=1690, recipient_verified=True)
                linked = source in ("original_form", "stopped_phone")
                if source in ("original_form", "changed_form_amount", "unverified_recipient"):
                    screen.update(status="vipps_form", direct_transition=True)
                    self.assertEqual(self.call(read, host=host)[0], 0)
                    screen.update(status="vipps_waiting")
                    del screen["direct_transition"]
                    screen["location_sha256"] = "f" * 64
                    self.assertEqual(self.call(read, host=host)[0], 1)
                    self.assertNotIn("phone", self.state()["native_meny_edit"])
                    screen["location_sha256"] = "e" * 64
                    if source == "changed_form_amount":
                        screen["amount_ore"] = review["quote"]["reservation_ore"]
                    if source == "unverified_recipient":
                        screen["recipient_verified"] = False
                if source == "stopped_phone":
                    state = self.state()
                    edit = state["native_meny_edit"]
                    edit["phone"] = {**edit["merchant"], "call_id": str(uuid.uuid4()), "ending": "not_dispatched",
                                     "reviewed_control": "Next", "amount_ore": 1690, "location_sha256": "e" * 64}
                    state_path.write_text(json.dumps(state))
                code, observed = self.call(read, host=host)
                self.assertEqual(code, 0 if linked else 1, observed)
                state = self.state()
                phone = state["native_meny_edit"]["phone"]
                if not linked:
                    self.assertEqual(set(phone), {"unattributed_waiting_observed_at"})
                else:
                    self.assertTrue(observed["result"]["vipps_request_observed"])
                    self.assertFalse(observed["result"]["vipps_click_acknowledged"])
                    expected = ({"status": "stopped_before_click", "reviewed_control": "Next"}
                                if source == "stopped_phone" else {"status": "no_permit_recorded"})
                    self.assertEqual(observed["result"]["vipps_dispatch"], expected)
                    self.assertEqual(phone["location_sha256"], screen["location_sha256"])
                    self.assertEqual(phone["amount_ore"], screen["amount_ore"])
                self.assertEqual("call_id" in phone, source == "stopped_phone")
                if source == "stopped_phone":
                    self.assertEqual(phone["ending"], "not_dispatched")
                past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                state["native_meny_edit"]["merchant"]["expires_at"] = past
                if "expires_at" in phone:
                    phone["expires_at"] = past
                state_path.write_text(json.dumps(state))
                before = len(self.frames)
                self.assertEqual(self.call(send, host=host)[0], 1)
                code, denied = self.call(archive, host=host)
                self.assertEqual(code, 1, denied)
                self.assertIn("delivery windows end", denied["error"])
                self.assertEqual(len(self.frames), before)
                self.assertIsNotNone(self.state()["pending_checkout"])

    def test_native_meny_edit_sent_form_with_hidden_recipient_blocks_phone_retry(self):
        request, review, _, review_host = self.begin_meny_edit()
        form = {"origin": "https://api.vipps.no", "path": "/dwo-api-application/v1/deeplink/vippsgateway",
                "location_sha256": "e" * 64, "official_url_verified": True, "direct_transition": True,
                "merchant": "MENY", "currency": "NOK", "amounts_ore": [1690], "recipient_verified": False,
                "remember_selected": False, "request_sent": True, "control": None}
        changes = {}

        def host(frame):
            if frame["operation"] == "submit_meny_edit":
                return self.native_payment_reply(frame, {"dispatched": True})
            if frame["operation"] == "observe_meny_vipps_form":
                return self.native_payment_reply(frame, {**form, **changes, "merchant_call_id": frame["arguments"]["merchant_call_id"]})
            return review_host(frame)

        submit = {**request, "action": "change_submit", "review_id": review["review_id"], "review_digest": review["review_digest"],
                  "approved_reservation_ore": review["quote"]["reservation_ore"]}
        self.assertEqual(self.call(submit, host=host)[0], 0)
        send = {**request, "action": "change_request_vipps", "amount_scope": "increase", "approved_phone_amount_ore": 1690}
        for changes in ({"request_sent": False}, {"control": {"label": "Next", "enabled": True, "count": 1}},
                        {"direct_transition": False}, {"amounts_ore": [1691]}, {"recipient_verified": 0}):
            with self.subTest(changes=changes):
                self.assertEqual(self.call(send, host=host)[0], 1)
                self.assertNotIn("phone", self.state()["native_meny_edit"])

        changes = {}
        self.assertEqual(self.call(send, host=host)[0], 1)
        state = self.state()
        self.assertEqual(set(state["native_meny_edit"]["phone"]), {"unattributed_waiting_observed_at"})
        self.assertEqual(state["pending_checkout"]["native_meny_payment"], request["edit_id"])
        count = len(self.frames)
        self.assertEqual(self.call(send, host=host)[0], 1)
        self.assertEqual(len(self.frames), count)
        self.assertNotIn("send_meny_vipps_request", [frame["operation"] for frame in self.frames])

    def test_native_meny_edit_phone_archive_waits_for_both_windows_across_rebind(self):
        from clients.dots_meny_delivery import digest

        begin, live, review_host = self.meny_edit_host("delivery_change")
        code, started = self.call(begin, host=review_host)
        self.assertEqual(code, 0, started)
        request = {"operation": "orders", "edit_id": started["result"]["edit_id"]}
        code, reviewed = self.call({**request, "action": "change_review"}, host=review_host)
        self.assertEqual(code, 0, reviewed)
        quote = reviewed["result"]
        reserve = quote["quote"]["reservation_ore"]
        gateway_visible = True

        def host(frame):
            op = frame["operation"]
            if op in {"submit_meny_edit", "send_meny_vipps_request"}:
                result = {"dispatched": True}
            elif op == "observe_meny_vipps_form":
                result = {"origin": "https://api.vipps.no", "path": "/dwo-api-application/v1/deeplink/vippsgateway",
                          "location_sha256": "e" * 64, "official_url_verified": True, "direct_transition": True,
                          "merchant": "MENY", "currency": "NOK", "merchant_call_id": frame["arguments"]["merchant_call_id"],
                          "amounts_ore": [reserve], "recipient_verified": True, "remember_selected": False,
                          "request_sent": False, "control": {"label": "Next", "enabled": True, "count": 1}}
            elif op == "observe_meny_payment_outcome" and gateway_visible:
                result = {"status": "vipps_form", "origin": "https://api.vipps.no", "path": "/dwo-api-application/v1/deeplink/vippsgateway",
                          "location_sha256": "e" * 64, "amount_ore": reserve, "recipient_verified": True,
                          "direct_transition": True, "merchant_call_id": frame["arguments"]["merchant_call_id"]}
            elif op == "observe_meny_payment_outcome":
                result = {"status": "shop_readback", "origin": "https://meny.no", "path": "/varer",
                          "account_sha256": self.binding["account_sha256"], "authenticated": True,
                          "order_id": None, "confirmation_visible": False, "no_payment_pending": True}
            else:
                return review_host(frame)
            return self.native_payment_reply(frame, result)

        code, submitted = self.call({**request, "action": "change_submit", "review_id": quote["review_id"],
                                     "review_digest": quote["review_digest"], "approved_reservation_ore": reserve}, host=host)
        self.assertEqual(code, 0, submitted)
        self.assertEqual(self.call({**request, "action": "change_reconcile"}, host=host)[0], 0)
        gateway_visible = False
        merchant_only = self.state()["native_meny_edit"]
        code, phone = self.call({**request, "action": "change_request_vipps", "amount_scope": "revised_reservation",
                                 "approved_phone_amount_ore": reserve}, host=host)
        self.assertEqual(code, 0, phone)
        self.assertTrue(phone["result"]["vipps_click_acknowledged"])

        path = self.root / "state/state.json"
        saved = self.state()
        edit = saved["native_meny_edit"]
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        for stage in ("merchant", "phone"):
            edit[stage].update(emitted_at=past, expires_at=past)
        issued = edit["phone"]
        path.write_text(json.dumps(saved))
        preview = {**request, "action": "change_archive_unknown", "original_executor_stopped": True}

        def assert_fenced():
            before = len(self.frames)
            code, denied = self.call(preview, host=host)
            self.assertEqual(code, 1, denied)
            self.assertIn("delivery windows end", denied["error"])
            self.assertEqual(len(self.frames), before)
            self.assertEqual(self.state()["pending_checkout"]["native_meny_payment"], request["edit_id"])
            self.assertEqual(self.state()["order_change"]["edit_id"], request["edit_id"])

        assert_fenced()
        # The original tab can disappear before a private Vipps action is observed.
        merchant_only["merchant"].update(emitted_at=past, expires_at=past)
        self.assertNotIn("phone", merchant_only)
        saved["native_meny_edit"] = merchant_only
        path.write_text(json.dumps(saved))
        assert_fenced()
        rebind = {"tab_id": "synthetic-observation-tab", "previous_tab_id": self.binding["tab_id"],
                  "original_tab_retired": True, "original_payment_closed": True, "edit_recovery": request["edit_id"]}
        code, rebound = self.run_session("rebind-tab", rebind, self.replacement_observation_host)
        self.assertEqual(code, 0, rebound)
        self.assertFalse(rebound["result"]["writes_enabled"])
        self.binding = {**self.binding, "tab_id": rebind["tab_id"]}
        assert_fenced()

        saved = self.state()
        edit = saved["native_meny_edit"]
        expired_original = "meny:2024-11-01T08:00/12:00"
        expired_target = "meny:2024-11-02T08:00/12:00"
        future_target = edit["delivery_change"]["slot_ref"]
        edit["delivery_change"]["slot_ref"] = edit["quote"]["target_slot_ref"] = expired_target
        edit["phone"] = {key: value for key, value in issued.items() if key != "ending"}
        path.write_text(json.dumps(saved))
        assert_fenced()
        edit["delivery_change"]["slot_ref"] = edit["quote"]["target_slot_ref"] = future_target
        edit["original"]["slot_ref"] = expired_original
        live["original"].update(slot_ref=expired_original, delivery_display="fredag 1. nov. kl. 08:00 - 12:00")
        edit["phone"] = {"request_observed_at": past, "location_sha256": "e" * 64, "amount_ore": reserve}
        path.write_text(json.dumps(saved))
        assert_fenced()  # The original day ended, but the move's later window is still open.
        edit["phone"] = {**issued, "ending": "not_dispatched"}
        path.write_text(json.dumps(saved))
        assert_fenced()

        # An older no-phone archive preview bound the same receipt without either delivery end.
        del edit["phone"]
        receipt = {key: value for key, value in edit["original"].items() if key != "cutoff_at"}
        legacy_facts = digest({"edit_id": edit["edit_id"], "review_digest": edit["review_digest"],
                               "merchant": edit["merchant"]["call_id"], "phone": None, "receipt": receipt,
                               "account": edit["account"], "browser_tab": self.binding["tab_id"]})
        stamp = datetime.now(timezone.utc)
        edit["archive_review"] = {"facts": legacy_facts, "observed_at": stamp.isoformat(),
                                  "digest": digest({"facts": legacy_facts, "observed_at": stamp.isoformat()}),
                                  "expires_at": (stamp + timedelta(minutes=5)).isoformat(),
                                  "outcome": "unknown", "original_order_unchanged": True}
        path.write_text(json.dumps(saved))
        old_accept = {**preview, "archive_digest": edit["archive_review"]["digest"], "owner_accepted_unknown": True,
                      "owner_confirmed_no_pending_payment": True}
        before = len(self.frames)
        self.assertEqual(self.call(old_accept, host=host)[0], 1)
        self.assertEqual(len(self.frames), before)
        edit["delivery_change"]["slot_ref"] = edit["quote"]["target_slot_ref"] = expired_target
        path.write_text(json.dumps(saved))
        self.assertEqual(self.call(old_accept, host=host)[0], 1)
        edit["phone"] = issued
        path.write_text(json.dumps(saved))
        code, result = self.call(preview, host=host)
        self.assertEqual(code, 0, result)
        evidence = result["result"]["archive_review"]
        self.assertEqual(evidence["delivery_windows_ended_at"], "2024-11-02T11:00:00+00:00")
        accept = {**preview, "archive_digest": evidence["digest"], "owner_accepted_unknown": True,
                  "owner_confirmed_no_pending_payment": True}
        live["no_payment_pending"] = False
        self.assertEqual(self.call(accept, host=host)[0], 1)
        self.assertIsNotNone(self.state()["pending_checkout"])
        live["no_payment_pending"] = True
        code, archived = self.call(accept, host=host)
        self.assertEqual(code, 0, archived)
        self.assertEqual(archived["result"]["status"], "edit_archived_unknown")
        self.assertFalse(archived["result"]["observed"])
        receipt = self.state()["native_meny_unknown_receipts"]["native_meny_edit"][request["edit_id"]]
        self.assertEqual((receipt["gateway_amount_ore"], receipt["gateway_location_sha256"]), (reserve, "e" * 64))
        self.assertIsNone(self.state()["pending_checkout"])
        self.assertIsNone(self.state()["order_change"])

    def test_meny_edit_fee_drift_requires_new_approval_and_handoff_is_never_replayed(self):
        request, review, live, host = self.begin_meny_edit()
        live["draft"]["payment"]["price_rows"][1][1:3] = [["delivery_price", 5000], ["picking_fee", 5800]]
        code, changed = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, changed)
        revised = changed["result"]
        self.assertTrue(revised["quote_changed"])
        self.assertEqual(revised["quote"]["reservation_ore"], review["quote"]["reservation_ore"])
        self.assertNotEqual(revised["review_digest"], review["review_digest"])
        code, stale = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 1, stale)
        command_id = str(uuid.uuid4())
        code, live_handoff = self.approve_meny_edit(request, revised, host, command_id=command_id)
        self.assertEqual(code, 0, live_handoff)
        self.assertTrue(live_handoff["result"]["owner_handoff_ready"])
        self.assertFalse(live_handoff["result"]["dispatch"])
        before = len(self.frames)
        code, historical = self.approve_meny_edit(request, revised, host, command_id=command_id)
        self.assertEqual(code, 0, historical)
        self.assertFalse(historical["result"]["owner_handoff_ready"])
        self.assertNotIn("next_control", historical["result"])
        self.assertEqual(historical["result"]["observation_scope"], "historical")
        code, duplicate = self.approve_meny_edit(request, revised, host)
        self.assertEqual(code, 1, duplicate)
        for conflict in (self.ensure(), {"operation": "orders", "action": "list"},
                         {"operation": "checkout", "action": "prepare"}):
            code, blocked = self.call(conflict, host=host)
            self.assertEqual(code, 1, blocked)
        self.assertEqual(len(self.frames), before)

    def test_meny_edit_reconcile_preserves_vipps_and_survives_loss_of_receipt(self):
        request, review, live, host = self.begin_meny_edit()
        code, approved = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, approved)
        reconcile = {**request, "action": "change_reconcile"}
        live["handoff"] = {"status": "payment_pending", "origin": "https://api.vipps.no",
                           "path": "/dwo-api-application/v1/deeplink/vippsgateway", "order_id": None, "reservation_ore": 14490}
        before = len(self.frames)
        code, pending = self.call(reconcile, host=host)
        self.assertEqual(code, 0, pending)
        self.assertTrue(pending["result"]["owner_payment_pending"])
        self.assertEqual([entry["operation"] for entry in self.frames[before:]], ["observe_edit_handoff"])
        live["handoff"] = {**live["ready"], "status": "edit_confirmed", "path": "/kassen/bekreftelse",
                           "order_id": live["original"]["order_number"], "visible_update_ack": False}
        code, plain = self.call(reconcile, host=host)
        self.assertEqual(code, 1, plain)
        self.assertNotIn("confirmation_observed_at", self.state()["native_meny_edit"])
        live["handoff"]["visible_update_ack"] = True
        live["lose_receipt"] = True
        code, lost = self.call(reconcile, host=host)
        self.assertEqual(code, 1, lost)
        self.assertIn("confirmation_observed_at", self.state()["native_meny_edit"])
        live["handoff"] = live["ready"]
        live["lose_receipt"] = False
        code, old = self.call(reconcile, host=host)
        self.assertEqual(code, 0, old)
        self.assertFalse(old["result"]["observed"])
        live["original"].update(status="confirmed", item_count=2, reservation_ore=14490, product_subtotal_ore=None,
                                edit_code_sha256=None,
                                items=[{"identity": line["identity"], "quantity": line["quantity"]}
                                       for line in live["draft"]["items"]])
        reconcile_id = str(uuid.uuid4())
        code, completed = self.call(reconcile, reconcile_id, host=host)
        self.assertEqual(code, 0, completed)
        self.assertEqual(completed["result"]["status"], "edit_observed")
        self.assertTrue(completed["result"]["original_confirmation_seen"])
        self.assertIsNone(completed["result"]["receipt_product_subtotal_ore"])
        self.assertFalse(completed["result"]["dispatch"])
        frame_count = len(self.frames)
        code, receipt = self.run_session("receipt", {"request_id": reconcile_id})
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["recorded_status"], "edit_observed")
        self.assertTrue(receipt["original_confirmation_seen"])
        self.assertNotIn("dispatch", receipt)
        self.assertNotIn("edit_id", receipt)
        self.assertEqual(len(self.frames), frame_count)

    def test_meny_edit_stale_original_and_wrong_draft_stop_and_terminal_cancel_releases_guard(self):
        request, review, live, host = self.begin_meny_edit()
        live["original"]["reservation_ore"] += 100
        code, overwritten = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 1, overwritten)
        self.assertIn("committed original MENY order changed", overwritten["error"])
        live["original"]["reservation_ore"] -= 100
        for field, bad in (("submit_label", "Til betaling"), ("ordinary_cart", True), ("account_sha256", "f" * 64),
                           ("edit_code_sha256", "e" * 64), ("address_sha256", "f" * 64)):
            saved = live["draft"][field]
            live["draft"][field] = bad
            code, wrong = self.approve_meny_edit(request, review, host)
            self.assertEqual(code, 1, wrong)
            live["draft"][field] = saved
        live["original"]["status"] = "cancelled"
        code, cancelled = self.call({**request, "action": "change_reconcile"}, host=host)
        self.assertEqual(code, 0, cancelled)
        self.assertEqual(cancelled["result"]["status"], "edit_original_order_cancelled")
        self.assertFalse(cancelled["result"]["dispatch"])
        code, ordinary = self.call({"operation": "cart", "action": "get"}, host=host)
        self.assertEqual(code, 0, ordinary)

    def test_meny_edit_package_prices_reconcile_with_goods_and_included_discounts(self):
        request, review, live, host = self.begin_meny_edit()
        draft = live["draft"]
        draft["items"][0]["unit_price_ore"] += 1000
        code, wrong = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 1, wrong)
        self.assertIn("package prices do not match", wrong["error"])
        self.assertEqual(self.state()["native_meny_edit"]["status"], "edit_review")

        draft["payment"]["price_rows"][1].append(["discounts", -1000])
        code, changed = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, changed)
        revised = changed["result"]
        self.assertTrue(revised["quote_changed"])
        self.assertTrue(revised["quote"]["price_breakdown"]["discounts_already_in_subtotal"])
        code, approved = self.approve_meny_edit(request, revised, host)
        self.assertEqual(code, 0, approved)
        self.assertTrue(approved["result"]["owner_handoff_ready"])

    def test_meny_edit_optional_receipt_subtotal_does_not_block_recovery(self):
        request, review, live, host = self.begin_meny_edit()
        discard = {**request, "action": "change_discard", "owner_confirmed_no_submit": True}
        live["original"]["product_subtotal_ore"] = 2500
        for code, refused in (self.approve_meny_edit(request, review, host), self.call(discard, host=host)):
            self.assertEqual(code, 1, refused)
        live["original"]["product_subtotal_ore"] = None
        code, discarded = self.call(discard, host=host)
        self.assertEqual(code, 0, discarded)
        self.assertEqual(discarded["result"]["status"], "edit_discarded")

        code, ordinary = self.call({"operation": "cart", "action": "get"}, host=host)
        self.assertEqual(code, 0, ordinary)

        request, review, live, host = self.begin_meny_edit(original_subtotal=None)
        live["original"]["product_subtotal_ore"] = 2000
        code, approved = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, approved)
        self.assertTrue(approved["result"]["owner_handoff_ready"])
        discard = {**request, "action": "change_discard", "owner_confirmed_no_submit": True}
        count = len(self.frames)
        code, too_soon = self.call(discard, host=host)
        self.assertEqual(code, 1, too_soon)
        self.assertIn("admission to expire", too_soon["error"])
        self.assertEqual(len(self.frames), count)
        pending = self.state()
        pending["native_meny_edit"]["owner_handoff_admit_by"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(pending))
        code, discarded = self.call(discard, host=host)
        self.assertEqual(code, 0, discarded)
        self.assertEqual(discarded["result"]["status"], "edit_discarded")

    def test_meny_edit_acknowledged_discrepancy_needs_fresh_exact_owner_acceptance(self):
        request, review, live, host = self.begin_meny_edit()
        code, approved = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, approved)
        reconcile = {**request, "action": "change_reconcile"}
        order = live["original"]
        updated_lines = [{"identity": line["identity"], "quantity": line["quantity"]} for line in live["draft"]["items"]]
        order.update(status="confirmed", item_count=2, items=updated_lines, reservation_ore=14590,
                     product_subtotal_ore=3690)
        code, no_ack = self.call(reconcile, host=host)
        self.assertEqual(code, 0, no_ack)
        self.assertFalse(no_ack["result"]["discrepancy_current"])

        live["handoff"] = {**live["ready"], "status": "edit_confirmed", "path": "/kassen/bekreftelse",
                           "order_id": order["order_number"], "visible_update_ack": True}
        order.update(item_count=1, items=updated_lines[:1], reservation_ore=12800, product_subtotal_ore=2500)
        code, repriced = self.call(reconcile, host=host)
        self.assertEqual(code, 0, repriced)
        self.assertEqual(repriced["result"]["discrepancy"]["product_subtotal_ore"], 2500)
        order.update(item_count=2, items=updated_lines, reservation_ore=14590, product_subtotal_ore=3690)
        code, reviewed = self.call(reconcile, host=host)
        self.assertEqual(code, 0, reviewed)
        difference = reviewed["result"]["discrepancy"]
        self.assertEqual(difference["reservation_ore"], 14590)
        self.assertEqual(reviewed["result"]["quote"]["reservation_ore"], 14490)
        self.assertTrue(reviewed["result"]["discrepancy_acceptance_required"])
        self.assertFalse(reviewed["result"]["observed"])

        acceptance = {**reconcile, "accept_observed_digest": difference["digest"]}
        live["handoff"] = {"status": "payment_pending", "origin": "https://api.vipps.no",
                           "path": "/dwo-api-application/v1/deeplink/vippsgateway", "order_id": None, "reservation_ore": 14490}
        code, pending = self.call(acceptance, host=host)
        self.assertEqual(code, 0, pending)
        self.assertTrue(pending["result"]["owner_payment_pending"])

        live["handoff"] = live["ready"]
        live["no_payment_pending"] = False
        code, unverified = self.call(acceptance, host=host)
        self.assertEqual(code, 1, unverified)
        self.assertIn("still unresolved", unverified["error"])
        live["no_payment_pending"] = True
        order.update(item_count=1, items=updated_lines[:1], reservation_ore=12800, product_subtotal_ore=2000)
        code, old = self.call(acceptance, host=host)
        self.assertEqual(code, 0, old)
        self.assertFalse(old["result"]["discrepancy_current"])
        self.assertEqual(old["result"]["status"], "edit_owner_pending")

        order.update(item_count=2, items=updated_lines, reservation_ore=14690, product_subtotal_ore=3690)
        code, changed = self.call(acceptance, host=host)
        self.assertEqual(code, 0, changed)
        self.assertTrue(changed["result"]["discrepancy_acceptance_required"])
        self.assertNotEqual(changed["result"]["discrepancy"]["digest"], difference["digest"])
        code, closed = self.call({**reconcile, "accept_observed_digest": changed["result"]["discrepancy"]["digest"]}, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "edit_acknowledged_with_drift")
        self.assertTrue(closed["result"]["discrepancy_accepted"])
        self.assertTrue(closed["result"]["original_confirmation_seen"])
        self.assertFalse(closed["result"]["observed"])
        self.assertFalse(closed["result"]["dispatch"])
        code, ordinary = self.call({"operation": "cart", "action": "get"}, host=host)
        self.assertEqual(code, 0, ordinary)

    def test_meny_edit_archives_verified_delivery_without_inferring_a_reservation(self):
        request, review, live, host = self.begin_meny_edit()
        code, approved = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, approved)
        order = live["original"]
        live["handoff"] = {**live["ready"], "status": "edit_confirmed", "path": "/kassen/bekreftelse",
                           "order_id": order["order_number"], "visible_update_ack": True}
        order.update(status="delivered", reservation_ore=None, edit_code_sha256="f" * 64)
        reconcile = {**request, "action": "change_reconcile"}
        code, reported = self.call(reconcile, host=host)
        self.assertEqual(code, 0, reported)
        discrepancy = reported["result"]["discrepancy"]
        self.assertTrue(discrepancy["delivered"])
        self.assertIsNone(discrepancy["reservation_ore"])
        code, closed = self.call({**reconcile, "accept_observed_digest": discrepancy["digest"]}, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "edit_original_order_delivered")
        self.assertFalse(closed["result"]["observed"])

    def test_meny_edit_date_only_delivery_closes_without_assuming_an_amendment(self):
        request, _, live, host = self.begin_meny_edit()
        order = live["original"]
        day = datetime.fromisoformat(order["slot_ref"][len("meny:"):].split("T", 1)[0])
        order.update(status="delivered", slot_ref=None, reservation_ore=None, edit_code_sha256=None,
                     delivery_display=(day + timedelta(days=1)).strftime("%d.%m.%Y"))
        reconcile = {**request, "action": "change_reconcile"}
        code, reported = self.call(reconcile, host=host)
        self.assertEqual(code, 0, reported)
        difference = reported["result"]["discrepancy"]
        self.assertTrue(difference["delivered"])
        self.assertFalse(difference["window_verified"])
        self.assertEqual(difference["delivery_day"], (day + timedelta(days=1)).date().isoformat())
        code, closed = self.call({**reconcile, "accept_observed_digest": difference["digest"]}, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "edit_original_order_delivered")
        self.assertFalse(closed["result"]["observed"])
        self.assertFalse(closed["result"]["original_confirmation_seen"])

    def test_meny_edit_fences_draft_reads_and_requires_exact_replacement_recovery(self):
        request, review, live, host = self.begin_meny_edit()
        count = len(self.frames)
        code, refused = self.call({"operation": "cart", "action": "get"}, host=host)
        self.assertEqual(code, 1, refused)
        self.assertEqual(len(self.frames), count)
        rebind = {"tab_id": "synthetic-observation-tab", "previous_tab_id": self.binding["tab_id"],
                  "original_tab_retired": True}
        code, refused = self.run_session("rebind-tab", rebind, self.replacement_observation_host)
        self.assertEqual(code, 1, refused)
        self.assertIn("use the original MENY edit", refused["error"])
        self.assertEqual(len(self.frames), count)
        recovery = {**rebind, "edit_recovery": request["edit_id"]}
        self.quantity = 1
        code, refused = self.run_session("rebind-tab", recovery, self.replacement_observation_host)
        self.assertEqual(code, 1, refused)
        self.assertIn("empty ordinary MENY cart", refused["error"])
        self.quantity = 0
        code, rebound = self.run_session("rebind-tab", recovery, self.replacement_observation_host)
        self.assertEqual(code, 0, rebound)
        self.assertFalse(rebound["result"]["writes_enabled"])
        self.binding = {**self.binding, "tab_id": rebind["tab_id"]}
        code, refused = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 1, refused)
        self.assertIn("original MENY edit tab or cutoff", refused["error"])
        discard = {**request, "action": "change_discard", "owner_confirmed_no_submit": True}
        code, closed = self.call(discard, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "edit_discarded")

    def test_meny_edit_replacement_readback_requires_original_handoff_closure(self):
        request, review, live, host = self.begin_meny_edit()
        code, approved = self.approve_meny_edit(request, review, host)
        self.assertEqual(code, 0, approved)
        pending = self.state()
        pending["native_meny_edit"]["owner_handoff_admit_by"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.root / "state/state.json").write_text(json.dumps(pending))
        rebind = {"tab_id": "synthetic-observation-tab", "previous_tab_id": self.binding["tab_id"],
                  "original_tab_retired": True, "edit_recovery": request["edit_id"]}
        code, rebound = self.run_session("rebind-tab", rebind, self.replacement_observation_host)
        self.assertEqual(code, 0, rebound)
        self.binding = {**self.binding, "tab_id": rebind["tab_id"]}
        live["original"].update(status="confirmed", item_count=2, reservation_ore=14490, product_subtotal_ore=3690,
                                items=[{"identity": line["identity"], "quantity": line["quantity"]}
                                       for line in live["draft"]["items"]])
        reconcile = {**request, "action": "change_reconcile"}
        live["no_payment_pending"] = False
        code, blocked = self.call(reconcile, host=host)
        self.assertEqual(code, 1, blocked)
        self.assertEqual(self.state()["native_meny_edit"]["status"], "edit_owner_pending")
        live["no_payment_pending"] = True
        code, closed = self.call(reconcile, host=host)
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["status"], "edit_observed")

    def test_native_target_cannot_be_adopted_by_a_second_household(self):
        def lose_write(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "manipulate_cart" else reply
        code, result = self.call(self.ensure(), host=lose_write)
        self.assertEqual(code, 1, result)
        original = self.root
        before = self.files()
        frame_count = len(self.frames)
        self.root = original.parent / "second-core"
        code, result = self.run_session("init", self.config)
        self.assertEqual(code, 1, result)
        self.assertIn("another original core household", result["error"])
        self.assertFalse((self.root / "state/state.json").exists())
        self.assertEqual(len(self.frames), frame_count)
        self.root = original
        self.assertEqual(before, self.files())
        self.assertEqual(self.writes, 1)
        code, result = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, result)
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 1)

    def test_shared_target_lock_stops_native_calls(self):
        registry = self.home / ".meal-concierge-dots-targets"
        lock = sorted(registry.glob("*.lock"))[0]
        with lock.open("r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, result = self.call(self.ensure())
            self.assertEqual(code, 1, result)
            self.assertIn("target already owned", result["error"])
            self.assertNotIn("pending_cart_change", self.state())
            self.assertEqual(self.frames, [])
        code, result = self.call(self.ensure())
        self.assertEqual(code, 0, result)
        self.assertEqual(self.writes, 1)

    def test_explicit_shared_registry_survives_calls_and_refuses_adoption_or_replacement(self):
        # A separate synthetic host has no legacy registry; its HOME is unchanged
        # across every call, while the shared state scope is outside both cores.
        self.home = self.root.parent / "shared-host-home"
        self.home.mkdir(mode=0o700)
        self.root = self.root.parent / "shared-core"
        shared = self.root.parent / "shared-state"
        shared.mkdir(mode=0o700)
        registry = shared / ".meal-concierge-dots-targets"
        config = {**self.config, "allow_cart_writes": False, "target_registry": str(registry)}
        code, result = self.run_session("init", config)
        self.assertEqual(code, 0, result)
        owner_files = {p.name: p.read_bytes() for p in registry.glob("*.json")}
        self.assertEqual(len(owner_files), 2)
        original_config = (self.root / "config.json").read_bytes()
        code, result = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["items"], [])
        self.assertEqual(self.writes, 0)
        self.assertFalse((self.home / ".meal-concierge-dots-targets").exists())
        self.assertEqual((self.root / "config.json").read_bytes(), original_config)
        self.assertEqual(owner_files, {p.name: p.read_bytes() for p in registry.glob("*.json")})
        code, result = self.run_session("call", {
            "request_id": str(uuid.uuid4()), "request": {"operation": "cart", "action": "get"}},
            environment={"XDG_STATE_HOME": str(shared / "unrelated-state-scope")})
        self.assertEqual(code, 0, result)
        self.assertFalse((shared / "unrelated-state-scope").exists())
        self.assertEqual(owner_files, {p.name: p.read_bytes() for p in registry.glob("*.json")})
        original_root = self.root
        self.root = original_root.parent / "second-shared-core"
        other_tab = {**self.binding, "browser_id": "synthetic-second-browser",
                     "tab_id": "synthetic-second-tab"}
        code, result = self.run_session("init", {**config, "browser_binding": other_tab})
        self.assertEqual(code, 1, result)
        self.assertIn("another original core household", result["error"])
        self.assertFalse((self.root / "state").exists())
        self.root = original_root
        frame_count = len(self.frames)
        lock = sorted(registry.glob("*.lock"))[0]
        with lock.open("r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, result = self.call({"operation": "cart", "action": "get"})
            self.assertEqual(code, 1, result)
        self.assertEqual(len(self.frames), frame_count)
        retained = shared / "retained-original-registry"
        registry.rename(retained)
        code, result = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 1, result)
        self.assertFalse(registry.exists())
        self.assertEqual(len(self.frames), frame_count)
        self.assertEqual(owner_files, {p.name: p.read_bytes() for p in retained.glob("*.json")})

    def test_registry_selection_rejects_legacy_bypass_and_invalid_scopes_before_init(self):
        original_root = self.root
        original_files = self.files()
        shared = original_root.parent / "registry-validation"
        shared.mkdir(mode=0o700)
        invalid = ["relative/.meal-concierge-dots-targets", str(shared / "different-name"),
                   str(shared / ".meal-concierge-dots-targets")]
        for index, path in enumerate(invalid):
            self.root = original_root.parent / ("invalid-core-" + str(index))
            code, result = self.run_session("init", {**self.config, "target_registry": path})
            self.assertEqual(code, 1, result)
            self.assertFalse(self.root.exists())
        # An existing private core directory cannot serve as its own registry scope.
        self.root = original_root
        code, result = self.run_session("init", {
            **self.config, "target_registry": str(self.root / ".meal-concierge-dots-targets")})
        self.assertEqual(code, 1, result)
        self.assertIn("outside the core root", result["error"])
        self.assertEqual(self.files(), original_files)
        self.assertFalse((shared / ".meal-concierge-dots-targets").exists())

    def test_disabled_writes_do_not_create_an_uncertain_journal(self):
        self.root = self.root.parent / "read-only-core"
        config = {"household": "Synthetic read-only household"}
        code, result = self.run_session("init", config)
        self.assertEqual(code, 0, result)
        before = self.files()
        code, result = self.call(self.ensure())
        self.assertEqual(code, 1, result)
        self.assertIn("disabled", result["error"])
        self.assertEqual(before, self.files())
        self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.frames, [])

    def test_host_attestations_require_json_booleans(self):
        def numeric_auth(frame):
            reply = self.host(frame)
            if frame["operation"] == "verify_new_cart":
                reply["result"]["authenticated"] = 1
            return reply
        code, result = self.call(self.ensure(), host=numeric_auth)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 0)
        self.assertNotIn("pending_cart_change", self.state())
        def numeric_dispatch(frame):
            reply = self.host(frame)
            if frame["operation"] == "manipulate_cart":
                reply["result"]["dispatched"] = 1
            return reply
        code, result = self.call(self.ensure(), host=numeric_dispatch)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.writes, 1)
        self.assertIn("pending_cart_change", self.state())
        code, result = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 1, result)
        self.assertIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 1)

    def test_read_first_policy_enables_original_household_without_rebinding(self):
        self.root = self.root.parent / "read-first-core"
        self.binding = {**self.binding, "tab_id": "synthetic-read-first-tab",
                        "account_sha256": "c" * 64, "cart_context_sha256": "d" * 64}
        config = {**self.config, "browser_binding": self.binding, "allow_cart_writes": False}
        code, result = self.run_session("init", config)
        self.assertEqual(code, 0, result)
        code, result = self.call({"operation": "setup", "action": "apply", "keep_current": True})
        self.assertEqual(code, 0, result)
        original_config = (self.root / "config.json").read_bytes()
        registry = self.home / ".meal-concierge-dots-targets"
        original_owners = {p.name: p.read_bytes() for p in registry.glob("*.json")}
        original_digest = self.state()["native_config_sha256"]
        code, result = self.call({"operation": "cart", "action": "get"})
        self.assertEqual(code, 0, result)
        before = self.files()
        code, result = self.call(self.ensure())
        self.assertEqual(code, 1, result)
        self.assertEqual(before, self.files())
        frames = list(self.frames)
        policy = {"operation": "native_cart_policy", "action": "set", "enabled": True,
                  "browser_binding": self.binding}
        command_id = str(uuid.uuid4())
        code, granted = self.call(policy, command_id)
        self.assertEqual(code, 0, granted)
        self.assertEqual(granted["result"], {"enabled": True})
        self.assertEqual(frames, self.frames)
        self.assertEqual((self.root / "config.json").read_bytes(), original_config)
        self.assertEqual({p.name: p.read_bytes() for p in registry.glob("*.json")}, original_owners)
        self.assertEqual(self.state()["native_config_sha256"], original_digest)
        code, result = self.call(self.ensure())
        self.assertEqual(code, 0, result)
        self.assertEqual(self.writes, 1)
        before = self.files()
        code, cached = self.call(policy, command_id)
        self.assertEqual(code, 0, cached)
        self.assertEqual(granted, cached)
        self.assertEqual(before, self.files())

    def test_disabled_policy_preserves_pending_reconciliation_and_cached_ending(self):
        def lose_write(frame):
            reply = self.host(frame)
            return None if frame["operation"] == "get_cart" and self.writes else reply
        command_id = str(uuid.uuid4())
        code, uncertain = self.call(self.ensure(), command_id, lose_write)
        self.assertEqual(code, 1, uncertain)
        pending = self.state()["pending_cart_change"]
        policy = {"operation": "native_cart_policy", "action": "set", "enabled": False,
                  "browser_binding": self.binding}
        code, result = self.call(policy)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.state()["pending_cart_change"], pending)
        code, result = self.call({**policy, "enabled": True})
        self.assertEqual(code, 1, result)
        self.assertIn("reconcile", result["error"])
        self.assertFalse(self.state()["native_cart_writes_enabled"])
        before = self.files()
        frames = list(self.frames)
        code, cached = self.call(self.ensure(), command_id)
        self.assertEqual(code, 1, cached)
        self.assertEqual(cached, uncertain)
        self.assertEqual(before, self.files())
        code, result = self.call(self.ensure(2))
        self.assertEqual(code, 1, result)
        self.assertEqual(before, self.files())
        self.assertEqual(self.frames, frames)
        code, result = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertEqual(code, 0, result)
        self.assertNotIn("pending_cart_change", self.state())
        self.assertEqual(self.writes, 1)
        code, result = self.call({**policy, "enabled": True})
        self.assertEqual(code, 0, result)
        code, result = self.call({"operation": "native_cart_policy", "action": "show"})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"], {"enabled": True})

    def test_policy_rejects_wrong_binding_and_non_boolean_without_intent(self):
        policy = {"operation": "native_cart_policy", "action": "set", "enabled": False,
                  "browser_binding": self.binding}
        before = self.files()
        for request in ({**policy, "enabled": 1},
                        {**policy, "browser_binding": {**self.binding, "account_sha256": "c" * 64}}):
            code, result = self.call(request)
            self.assertEqual(code, 1, result)
            self.assertEqual(before, self.files())
        self.assertEqual(self.frames, [])

    def test_interactive_terminal_accepts_long_json_and_restores_input_mode(self):
        master, slave = os.openpty()
        original = termios.tcgetattr(slave)
        child = subprocess.Popen([sys.executable, "-I", "-B", str(SOURCE / "clients/dots_session.py"),
                                  "init", "--root", str(self.root.parent / "terminal-core")],
                                 stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env={**os.environ, "HOME": str(self.home)})
        try:
            self.assertTrue(select.select([child.stdout], [], [], 45)[0])
            self.assertEqual(json.loads(child.stdout.readline())["kind"], "core_ready")
            self.assertFalse(termios.tcgetattr(slave)[3] & (termios.ICANON | termios.ECHO))
            data = b" " * 5120 + b'{"household":"Synthetic terminal household"}\n'
            while data:
                data = data[os.write(master, data):]
            self.assertTrue(select.select([child.stdout], [], [], 45)[0])
            result = json.loads(child.stdout.readline())
            self.assertTrue(result["ok"], result)
            child.wait(timeout=10)
            self.assertEqual(child.returncode, 0)
            self.assertEqual(child.stderr.read(), b"")
            restored = termios.tcgetattr(slave)
            if sys.platform == "darwin":
                # Darwin sets PENDIN when canonical mode is restored. It is
                # pending-input state, not a terminal setting left changed.
                restored[3] &= ~termios.PENDIN
                original[3] &= ~termios.PENDIN
            self.assertEqual(restored, original)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
            child.stdout.close()
            child.stderr.close()
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main()

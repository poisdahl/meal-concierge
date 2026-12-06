"""Installed Dot plans a week, shops via Swedish MCP frames and checks its native receipt."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import select
import subprocess
import unittest
import uuid
from zoneinfo import ZoneInfo

import install
import test_installed_dots
from core import StateStore
from service import Application


class InstalledMathemWeekTests(unittest.TestCase):
    def setUp(self):
        fixture = test_installed_dots.InstalledDotsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.release, _build = fixture.stage()
        fixture.select(self.release, _build)
        self.root, self.home = fixture.root, fixture.home
        manifest = install.bounded_json(self.home / "runtime.json")
        manifest["paths"]["socket"] = str(self.home / "service.sock")
        install.write_json(self.home / "runtime.json", manifest)
        planning = Application(
            StateStore(self.home / "state", {"provider": "none", "household": "Synthetic planning"}), None, None
        )
        with planning.store.locked() as state:
            # Exercise only the synthetic app and browser, without public dietary-detail HTTP reads.
            for field in ("rules", "avoid", "allergies_or_sensitivities"):
                state["profile"]["diet"][field] = []
        planning.recipes.search(limit=1)
        self.items = {}
        self.catalog = {
            "pasta": {
                "id": 101,
                "name": "Pasta",
                "description": "500 g",
                "price": "20,00 kr",
                "unitPrice": "40,00 kr",
                "unitName": "kg",
            },
            "ris": {
                "id": 102,
                "name": "Ris",
                "description": "1 kg",
                "price": "30,00 kr",
                "unitPrice": "30,00 kr",
                "unitName": "kg",
            },
        }
        for product in self.catalog.values():
            product.update(
                brand="Test",
                url=f"https://www.mathem.se/se/products/{product['id']}-fixture/",
                availability={"isAvailable": True, "description": "Tillgänglig", "code": "available"},
            )
        self.address = "Testgatan 1"
        self.delivery_date = datetime.now(ZoneInfo("Europe/Stockholm")).date() + timedelta(days=3)
        swedish_months = "jan feb mar apr maj jun jul aug sep okt nov dec".split()
        day = self.delivery_date
        label = f"{day.day}. {swedish_months[day.month - 1]}"
        self.delivery_name = "Hemleverans mellan 09 och 12, " + label
        self.delivery_display = "09:00 - 12:00, " + label
        start = datetime(day.year, day.month, day.day, 9, tzinfo=ZoneInfo("Europe/Stockholm"))
        self.slot = {
            "id": 77,
            "name": self.delivery_name,
            "openDatetime": start.isoformat(),
            "closeDatetime": (start + timedelta(hours=3)).isoformat(),
            "cutoffTime": (start - timedelta(hours=12)).isoformat(),
            "expireAt": None,
            "price": "0,00 kr",
            "isFull": False,
            "isUnavailable": False,
            "isSelected": False,
        }
        self.orders = []
        self.writes = []
        self.frame_count = 0
        self.searched = set()
        self.conf = {
            "household": "Synthetic planning",
            "plugin_id": "plugin_fixture_mathem",
            "selected_address_id": 20,
            "browser_binding": {
                "origin": "https://www.mathem.se",
                "browser_id": "fixture",
                "tab_id": "main",
                "account_sha256": "a" * 64,
                "cart_context_sha256": "b" * 64,
            },
        }

    def cart(self):
        lines = [
            {
                "product": product,
                "quantity": self.items[product["id"]],
                "totalGrossAmount": str(int(product["price"].split(",")[0]) * self.items[product["id"]]),
            }
            for product in self.catalog.values()
            if self.items.get(product["id"])
        ]
        total = sum(int(line["totalGrossAmount"]) for line in lines)
        return {
            "groups": [{"items": lines}],
            "productQuantityCount": sum(line["quantity"] for line in lines),
            "totalGrossAmount": str(total),
            "totalBreakdown": {
                "subtotal": str(total),
                "total": str(total),
                **{
                    k: "0"
                    for k in ("bottleDeposit", "couponDiscount", "deliveryFee", "packaging", "productDiscounts", "surcharge")
                },
            },
            "deliveryAddress": self.address,
            "deliverySlot": {k: self.slot[k] for k in ("id", "name", "cutoffTime", "expireAt")}
            if self.slot["isSelected"]
            else None,
            "url": "https://www.mathem.se/se/cart/",
            "validationMessages": [],
        }

    def store(self, tool, arguments):
        if tool == "get_delivery_addresses":
            return {"result": [{"id": 20, "address": self.address, "isPrimary": True, "isSelected": True}]}
        if tool == "get_cart":
            return self.cart()
        if tool == "product_search":
            queries = arguments["queries"]
            self.searched.update(q.casefold() for q in queries)
            return {"result": [{"query": q, "hasMore": False, "products": [self.catalog[q.casefold()]]} for q in queries]}
        if tool == "manipulate_cart":
            self.writes.append(tool)
            for op in arguments["operations"]:
                product_id = op["productId"]
                self.items[product_id] = self.items.get(product_id, 0) + op["quantity"]
            return self.cart()
        if tool == "get_delivery_slots":
            return {"deliveryDate": self.delivery_date.isoformat(), "slots": [self.slot]}
        if tool == "select_delivery_slot":
            self.writes.append(tool)
            self.assertEqual(arguments["delivery_slot_id"], self.slot["id"])
            self.slot["isSelected"] = True
            return self.cart()["deliverySlot"]
        if tool == "get_orders":
            return {"orders": self.orders, "hasMore": False}
        if tool == "get_order":
            return self.orders[0]
        if tool == "order_tracking":
            return {"orderNumber": "12345", "status": "paid_and_modifiable"}
        raise AssertionError(tool)

    def browser(self, op, arguments):
        site = "https://www.mathem.se/se/"
        account = {
            "account_url": site + "account/delivery/",
            "address_edit_urls": [site + "account/delivery/edit/20/"],
            "signed_in": True,
            "address": self.address,
        }
        if op == "mathem_connect":
            return {key: value for key, value in account.items() if key != "address"} | {
                "cart_url": site + "cart/",
                "ordinary_cart": True,
                "complete": True,
                "items": [{"product_id": k, "quantity": v} for k, v in self.items.items()],
            }
        if op == "mathem_checkout_review":
            cart = self.cart()
            total = cart["totalGrossAmount"] + ",00 kr"
            count = cart["productQuantityCount"]
            return {
                **account,
                "url": site + "checkout/confirm/",
                "new_order": True,
                "available": True,
                "delivery": self.delivery_display,
                "masked_card": "•••• 1234",
                "items": [
                    {
                        "product_id": str(line["product"]["id"]),
                        "title": line["product"]["name"],
                        "subtitle": line["product"]["description"] + ", Test",
                        "quantity": line["quantity"],
                    }
                    for line in cart["groups"][0]["items"]
                ],
                "pay_controls": ["Bekräfta och betala " + total],
                "amount_rows": [
                    {"label": label, "value": total} for label in (f"{count} varor", "Delsumma", "Totalt inkl. moms")
                ],
            }
        if op == "mathem_checkout_submit":
            self.assertEqual(self.browser("mathem_checkout_review", {}), arguments["approved_observation"])
            self.writes.append(op)
            cart = self.cart()
            self.orders.append(
                {
                    "orderNumber": "12345",
                    "currency": "SEK",
                    "grossAmount": int(cart["totalGrossAmount"]),
                    "deliveryDate": self.delivery_date.isoformat(),
                    "deliverySlotDisplay": self.delivery_display,
                    "products": deepcopy(cart["groups"][0]["items"]),
                }
            )
            self.items.clear()
            self.slot["isSelected"] = False
            return {"clicked": True, "before_click": arguments["approved_observation"], "url": site + "checkout/success/"}
        if op == "mathem_receipt":
            return {
                **account,
                "url": site + "account/orders/12345/",
                "order_number": "12345",
                "total_label": "Totalt inkl. moms",
                "total": str(self.orders[0]["grossAmount"]) + ",00 kr",
            }
        raise AssertionError(op)

    def run_cli(self, commands, value):
        env = {**os.environ, "HOME": str(self.root)}
        with subprocess.Popen(
            [self.release / "venv/bin/python", "-I", "-B", self.release / "foreground.py", "--home", self.home, *commands],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.root,
            env=env,
            text=True,
        ) as proc:
            try:

                def write(data):
                    proc.stdin.write(json.dumps(data) + "\n")
                    proc.stdin.flush()

                if value is not None:
                    write(value)
                if commands[0] in {"call", "tools"}:
                    proc.stdin.close()
                while select.select([proc.stdout], [], [], 60)[0]:
                    line = proc.stdout.readline()
                    if not line:
                        self.fail(proc.stderr.read())
                    frame = json.loads(line)
                    if frame.get("kind") not in {"mathem_app_request", "mathem_browser_request"}:
                        self.assertEqual(proc.wait(10), 0, frame)
                        self.assertTrue(frame["ok"], frame)
                        return frame
                    self.frame_count += 1
                    reply = {key: frame[key] for key in ("arguments_sha256",)}
                    if frame["kind"] == "mathem_browser_request":
                        self.assertEqual(frame["browser_binding"], self.conf["browser_binding"])
                        reply.update(
                            operation=frame["operation"],
                            browser_binding=frame["browser_binding"],
                            result=self.browser(frame["operation"], frame["arguments"]),
                        )
                    else:
                        self.assertEqual(
                            (frame["plugin_id"], frame["endpoint"]), ("plugin_fixture_mathem", "https://www.mathem.se/mcp")
                        )
                        reply.update(
                            tool=frame["tool"],
                            plugin_id=frame["plugin_id"],
                            structuredContent=self.store(frame["tool"], frame["arguments"]),
                        )
                    write(
                        {
                            **reply,
                            "reply_to": frame["call_id"],
                            "observed_at": datetime.now(timezone.utc).isoformat(),
                            "isError": False,
                        }
                    )
                self.fail("installed runner did not return a Mathem frame")
            finally:
                if proc.poll() is None:
                    proc.kill()

    def planning(self, **request):
        return self.run_cli(["call", str(uuid.uuid4())], request)["result"]

    def shop(self, **request):
        return self.run_cli(["native-mathem", "call"], {"request_id": str(uuid.uuid4()), "request": request})["result"]

    def test_saved_menu_to_native_paid_receipt(self):
        discovery = self.run_cli(["tools"], None)
        self.assertEqual(set(discovery["store_connections"]), {"oda", "meny", "mathem", "none"})
        self.assertIn("library-call", discovery["native_mathem"]["actions"])
        selected = self.planning(operation="setup", action="apply", keep_current=False, changes={"store_choice": "mathem"})
        self.assertEqual(selected["store_readiness"]["shopping_storage"]["status"], "no_local_registration")
        self.planning(operation="setup", action="apply", keep_current=True)
        recipe = {
            "name": "Fixture weekly pantry",
            "portions": 2,
            "ingredients": [
                {"raw": "100 g pasta", "item": "pasta", "quantity": 100, "unit": "g", "scalable": True},
                {"raw": "100 g ris", "item": "ris", "quantity": 100, "unit": "g", "scalable": True},
            ],
            "steps": ["Cook."],
            "source": {"kind": "user", "publisher": "Fixture", "relationship": "user_supplied"},
            "rights": {"storage": "full", "credit": "Fixture"},
        }
        saved = self.planning(operation="recipes", action="save", recipe=recipe, idempotency_key="week-recipe")["recipe"]
        monday = self.delivery_date - timedelta(days=self.delivery_date.weekday())
        menu = self.planning(
            operation="menu",
            action="save",
            menu={
                "week": monday.strftime("%G-W%V"),
                "dishes": [{"recipe_ref": {"id": saved["id"], "revision": saved["revision"]}, "portions": 14}],
                "schedule": [
                    {"day": (monday + timedelta(days=i)).isoformat(), "meal": recipe["name"], "portions": 2}
                    for i in range(7)
                ],
            },
        )["menu"]
        ref = {key: menu[key] for key in ("menu_id", "revision", "digest")}
        self.run_cli(["native-mathem", "init"], self.conf)
        frames = self.frame_count
        ready = self.planning(operation="status", response_view="agent")["store_readiness"]
        self.assertEqual(ready["connection_check"]["status"], "historical_enrollment")
        self.assertEqual(ready["shopping_storage"]["command"], "native-mathem call")
        self.assertEqual(self.frame_count, frames)
        original = self.conf["browser_binding"]["tab_id"]
        self.conf["browser_binding"]["tab_id"] = "next-visit"
        reopened = self.shop(operation="mathem_browser", action="replace_tab", previous_tab_id=original, tab_id="next-visit")
        self.assertEqual(reopened["status"], "browser_rebound")
        self.shop(operation="setup", action="apply", keep_current=True)
        shopping_list = self.shop(operation="shopping_list", action="get")
        rice = next(row for row in shopping_list["items"] if row["item"] == "ris")
        rice_quote = self.shop(operation="shopping_list", action="quote", menu_ref=ref,
                               list_ref=shopping_list["list_ref"], selected_requirement_ids=[rice["id"]])
        self.assertEqual((rice_quote["status"], rice_quote["currency"], rice_quote["merchandise_ore"]),
                         ("quoted", "SEK", 3000))
        self.assertEqual(self.searched, {"ris"})
        self.assertEqual(self.writes, [])
        base = {"operation": "products", "action": "prepare", "menu_ref": ref}
        first = self.shop(**base)["product_plan"]
        choices = [
            {"requirement_id": row["requirement_id"], "candidate_refs": [self.catalog[row["item"]]["id"]]}
            for row in first["requirements"]
        ]
        plan = self.shop(**base, candidate_approvals=choices)["product_plan"]
        self.assertEqual(plan["status"], "prepared", plan["unresolved_requirements"])
        applied = self.shop(
            operation="products",
            action="apply",
            menu_ref=ref,
            candidate_approvals=Application._plan_approvals(plan),
            ingredient_decisions=plan["ingredient_decisions"],
            budget_ore=plan["budget_ore"],
            price_mode=plan["price_mode"],
            product_plan_digest=plan["product_plan_digest"],
            cart_change_requested=True,
        )
        self.assertTrue(applied["applied"], applied)
        self.assertEqual(self.items, {101: 2, 102: 1})
        self.assertEqual(self.searched, {"pasta", "ris"})
        slots = self.shop(operation="delivery", action="list", date=self.delivery_date.isoformat())
        selected = self.shop(operation="delivery", action="select", slot_ref=slots["slots"][0]["slot_ref"])
        self.assertTrue(selected["selected"], selected)
        quote = self.shop(operation="checkout", action="prepare")
        self.assertEqual(quote["summary"]["total"], 70)
        confirm = {
            "request_id": str(uuid.uuid4()),
            "request": {"operation": "checkout", "action": "confirm", "confirmation_id": quote["confirmation_id"]},
        }
        outcome = self.run_cli(["native-mathem", "call"], confirm)["result"]
        self.assertTrue(outcome["confirmed"], outcome)
        self.assertEqual(outcome["order_id"], "12345")
        final_frame_count = self.frame_count
        replay = self.run_cli(["native-mathem", "call"], confirm)
        self.assertTrue(replay["historical"])
        receipt = self.run_cli(["native-mathem", "receipt"], {"request_id": confirm["request_id"]})
        self.assertEqual(receipt, replay)
        self.assertEqual(self.frame_count, final_frame_count)
        self.assertEqual(self.writes, ["manipulate_cart", "select_delivery_slot", "mathem_checkout_submit"])

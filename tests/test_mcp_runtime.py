"""MC-01: real SDK/stdio bridge -> real Unix Server/Application, synthetic stores.

Run in a fresh Python 3.12.12 venv with mcp-requirements.txt, using python -I.
The macOS smoke sets MC01_MACOS_SMOKE=1 to attest its pinned Python 3.12.10
patch, the compatible build available on the macOS runner. This deliberately
lives outside the dependency-light fleet unittest roots.
--codex additionally runs an installed, already authenticated Codex CLI; it
does not register a server or change saved client configuration.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
from copy import deepcopy
from contextlib import asynccontextmanager, contextmanager
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve()
CORE = HERE.parents[1]
ROOT = CORE
sys.path[:0] = [str(CORE), str(HERE.parent), str(ROOT)]


def isolated_runtime():
    expected_python = (3, 12, 10) if os.environ.get("MC01_MACOS_SMOKE") == "1" else (3, 12, 12)
    assert sys.version_info[:3] == expected_python, f"tested runtime is Python {'.'.join(map(str, expected_python))}"
    assert sys.flags.isolated and sys.prefix != sys.base_prefix, "use a fresh venv with python -I"
    assert "include-system-site-packages = false" in (Path(sys.prefix) / "pyvenv.cfg").read_text()
    for name in ("hermes_cli", "hermes_agent", "tools"):
        assert importlib.util.find_spec(name) is None, f"unexpected inherited module: {name}"
    for path in sys.path:
        if "site-packages" in path:
            assert Path(path).is_relative_to(sys.prefix), path
    expected = dict(line.split("==") for line in (HERE.parent / "mcp-requirements.txt").read_text().splitlines() if line and not line.startswith("#"))
    actual = {d.metadata["Name"].lower().replace("_", "-"): d.version for d in importlib.metadata.distributions()}
    assert actual == expected, (actual, expected)
    return {"python": sys.version.split()[0], "dependencies": actual, "hermes": "absent"}


def no_external_network(event, args):
    # Actual socket authentication, framing and dispatch remain untouched.
    if event in {"socket.connect", "socket.bind"}:
        import socket
        assert args[0].family == socket.AF_UNIX, "synthetic probe attempted network access"


def serve(root):
    isolated_runtime()
    sys.addaudithook(no_external_network)
    from test_meal_concierge_mathem import MathemShop
    from test_meal_concierge import FakeMeny, FakeOda
    from core import StateStore
    from service import Application, Server, config
    from test_meny_provider_diagnostics import fake_adapter, client_for, SECRET

    # Dedicated synthetic adapter process; it never launches a browser or uses a store.
    diagnostic_client = client_for(fake_adapter(root,
        stdout=json.dumps({"success": False, "error": "Failed to read: " + SECRET}),
        stderr="Failed to send: " + SECRET, invocation_log=root / 'diagnostic-invocations'))

    class Shop(MathemShop):
        def probe(self, **kwargs):
            return {**super().probe(**kwargs), "server": {"name": root.name, "version": "synthetic"}}

        def call(self, tool, arguments, **kwargs):
            if tool == "product_search" and (
                arguments["queries"][0] in {"wire-diagnostic", "wire-invalid-metadata"} or (root / "diagnostic-mode").exists()
            ):
                from meny import MenyBrowserError
                try:
                    diagnostic_client._invoke('eval', '--stdin', stdin='1')
                except MenyBrowserError as exc:
                    if arguments["queries"][0] == "wire-invalid-metadata":
                        # Simulate incompatible optional metadata at the service wire boundary.
                        exc.provider_failure = {**exc.provider_failure, 'class': SECRET, 'raw_error': SECRET}
                    raise
            if tool == "manipulate_cart" and (root / "hold").exists():
                (root / "dispatched").write_text(json.dumps(arguments))
                deadline = time.monotonic() + 20
                while not (root / "release").exists():
                    if time.monotonic() > deadline:
                        raise RuntimeError("test failed to release synthetic provider")
                    time.sleep(0.02)
            result = super().call(tool, arguments, **kwargs)
            if tool == "product_search":
                # The existing Mathem fixture defaults to the number returned;
                # product planning requires the actual requested search bound.
                result["scope"]["requested_size"] = arguments.get("size", 1)
                query = arguments["queries"][0]
                if query == "wire-empty":
                    result["products"] = []
                    result["scope"]["returned"] = 0
                if query.startswith("wire-continuation-"):
                    index = int(query.removeprefix("wire-continuation-").split(" ", 1)[0])
                    original = result["products"][0]
                    result["products"] = []
                    for variant in range(5):
                        product = deepcopy(original)
                        product["product_ref"] = 20_000 + index * 10 + variant
                        product["product_id"] = product["product_ref"]
                        product["name"] = query
                        product["dietary_evidence"] = {"ingredients": "Observed retailer ingredient text. " * 220}
                        result["products"].append(product)
                    result["scope"]["returned"] = len(result["products"])
            with (root / "provider.jsonl").open("a") as log:
                log.write(json.dumps({"tool": tool, "arguments": arguments}) + "\n")
            return result

    class ObservedApplication(Application):
        def _products_operation(self, request, **kwargs):
            result = super()._products_operation(request, **kwargs)
            with (root / "internal-plan-sizes.jsonl").open("a") as log:
                log.write(json.dumps({"bytes": len(json.dumps(result).encode())}) + "\n")
            return result

        def handle(self, request):
            result = super().handle(request)
            with (root / "application.jsonl").open("a") as log:
                log.write(json.dumps({"request": request, "result": result}) + "\n")
            return result

    settings = config(root / "config.json")
    shop = {"mathem": Shop, "oda": FakeOda, "meny": FakeMeny}[settings["provider"]]()
    app = ObservedApplication(StateStore(root / "state", settings), shop, None)
    Server(root / "service.sock", os.getgid(), os.getuid(), app).run()


@contextmanager
def household(provider="mathem"):
    # /tmp keeps the Darwin Unix socket path below its 104-byte bound.
    with tempfile.TemporaryDirectory(prefix="mc01-", dir=os.environ.get("MC01_SCRATCH", "/tmp")) as directory:
        root = Path(directory)
        (root / "config.json").write_text(json.dumps({
            "household": "MC01-" + uuid.uuid4().hex, "instance": root.name,
            "provider": provider, "confirmation_policy": "fresh", "profile_overrides": {},
        }))
        with (root / "service.log").open("w+") as log:
            command = ([sys.executable, "-I", str(CORE / "service.py"), "--config", str(root / "config.json"),
                        "--state", str(root / "state"), "--socket", str(root / "service.sock")]
                       if provider == "none" else [sys.executable, "-I", str(HERE), "--serve", str(root)])
            process = subprocess.Popen(command,
                                       env={"PATH": os.defpath, "HOME": str(root),
                                            "MC01_MACOS_SMOKE": os.environ.get("MC01_MACOS_SMOKE", "0")},
                                       stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 10
                while not (root / "service.sock").exists():
                    assert process.poll() is None, (root / "service.log").read_text()
                    assert time.monotonic() < deadline, "test socket startup timeout"
                    time.sleep(0.02)
                try:
                    yield root, process
                except BaseException:
                    for name in ("service.log", "bridge.log", "codex.stderr"):
                        path = root / name
                        if path.exists():
                            print(name + ":\n" + path.read_text()[-12000:], file=sys.stderr)
                    raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@asynccontextmanager
async def session(root, *, killable=False, socket=None):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    args = ["-I", str(HERE), "--bridge", str(root)] if killable else ["-I", str(CORE / "mcp_server.py")]
    server_env = {"MEAL_CONCIERGE_SOCKET": str(socket or root / "service.sock"), "HOME": str(root)}
    if os.environ.get("MC01_MACOS_SMOKE") == "1":
        server_env["MC01_MACOS_SMOKE"] = "1"
    params = StdioServerParameters(command=sys.executable, args=args, env=server_env, cwd=str(root))
    with (root / "bridge.log").open("a") as log:
        async with stdio_client(params, errlog=log) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=15) as client:
                initialized = await client.initialize()
                assert initialized.server_info.name == "meal-concierge"
                assert initialized.server_info.version == "2.0.0"
                yield client, initialized


async def call(client, tool, **args):
    result = await client.call_tool("meal_concierge_" + tool, args)
    assert not result.is_error, result
    text = json.loads(result.content[0].text)
    if tool in {"shopping_list", "setup", "catalog", "menu", "products", "status", "recipes", "recipe_discovery", "cart", "orders", "profile", "recipe_web_search", "recipe_web_read"}:
        assert len(result.content) == 1 and result.content[0].type == "text", result
        assert result.structured_content is None, result
        assert isinstance(text, dict), result
        assert len(result.model_dump_json(by_alias=True)) < 45_000, "actual MCP envelope exceeded agent budget"
    else:
        assert isinstance(result.structured_content, dict), result
        assert text == result.structured_content, "text/structured output diverged"
    return text


async def wait_file(path):
    async with asyncio.timeout(10):
        while not path.exists():
            await asyncio.sleep(0.02)


async def no_store_checks(root):
    from test_meal_concierge_planner import recipe
    async with session(root) as (client, initialized):
        status = await call(client, "status")
        assert status["integration"]["status"] == "not_configured"
        question = (await call(client, "setup", action="show"))["question"]
        assert "?" in question and all(choice in question for choice in
                                       ("Oda", "MENY", "Mathem", "without a store")), question
        setup = await call(client, "setup", action="apply", keep_current=True)
        assert setup["current"]["provider"] == "none"
        assert "checkout_payment" not in setup["current"]
        assert (await call(client, "setup", action="show"))["question"] is None
        saved = (await call(client, "recipe_write", recipe=recipe("Rice dish", "rice", ingredient="ris"),
                            idempotency_key="no-store-recipe"))["recipe"]
        planned = await call(client, "menu", action="plan", planner_input={
            "selection_mode":"agent", "days":[1], "portions":2,
            "candidates":[{"recipe_ref":{"id":saved["id"],"revision":saved["revision"]}}]})
        # Agent presentation returns the exact save reference with the proposal.
        reference = planned.get("save_ref") or planned.get("plan", {}).get("save_ref")
        assert reference, planned
        await call(client, "menu", action="save", planner_ref=reference)
        listing = await call(client, "shopping_list")
        assert listing["items"][0]["item"] == "ris", listing
        listing = await call(client, "shopping_list", action="update", list_ref=listing["list_ref"],
                             extra_items=[{"id":"coffee","item":"Kaffe"}])
        matched = await call(client, "shopping_list", action="match", list_ref=listing["list_ref"])
        assert matched["matching_status"] == "not_configured"
        assert matched["items"] == listing["items"]
        failed = await client.call_tool("meal_concierge_cart", {"action":"get"})
        assert "No store" in failed.content[0].text, failed
    print(json.dumps({"no_store": "real service + SDK recipes/menu/list; optional matching; commerce refused"}), flush=True)


async def connected_store_checks(root, provider):
    methods = {"oda": ["saved_card", "vipps"], "meny": ["vipps"], "mathem": ["saved_card"]}
    async with session(root) as (client, _):
        setup = await call(client, "setup", action="show")
        assert setup["current"]["provider"] == provider
        assert setup["current"]["payment_choices"] == methods[provider]
        assert setup["store_readiness"]["provider"] == provider
        await call(client, "setup", action="apply", keep_current=True)
        assert (await call(client, "setup", action="show"))["question"] is None
        cart = await call(client, "cart", action="get")
        assert cart["cart_digest"], cart


async def sdk_checks(root, process):
    from core import cart_summary
    from mcp_server import (
        MCP_PRODUCT_WIRE_BUDGET, _compact_product_selection, _mcp_text_wire_chars,
    )
    from test_meal_concierge_recipes import full_recipe, menu

    compact_shared = _compact_product_selection({
        "products": [], "counts_toward_cart_and_totals": False,
        "shared_package_allocation": {
            "requirement_ids": ["req:a", "req:b"], "candidate_ref": 10,
            "owner_requirement_id": "req:a", "package_count": 1,
            "quantity_basis": "one shared package", "authorized_by": "current_user",
        },
    })
    assert compact_shared["counts_toward_cart_and_totals"] is False
    assert compact_shared["shared_package_allocation"]["requirement_ids"] == ["req:a", "req:b"]

    async with session(root) as (client, initialized):
        discovered = await client.list_tools()
        source = ast.parse((CORE / "mcp_server.py").read_text())
        expected = {n.name for n in source.body if isinstance(n, ast.FunctionDef) and n.name.startswith("meal_concierge_")}
        assert {t.name for t in discovered.tools} == expected
        for tool in discovered.tools:
            assert tool.input_schema["type"] == "object"
            description = (tool.description or "").casefold()
            assert "cli.py" not in description and "local cli" not in description, tool.name
            if tool.name in {"meal_concierge_shopping_list", "meal_concierge_setup", "meal_concierge_catalog", "meal_concierge_profile", "meal_concierge_recipe_web_search", "meal_concierge_recipe_web_read", "meal_concierge_recipe_image", "meal_concierge_menu", "meal_concierge_products", "meal_concierge_status", "meal_concierge_recipes", "meal_concierge_recipe_discovery", "meal_concierge_cart", "meal_concierge_orders"}:
                assert tool.output_schema is None
            else:
                assert tool.output_schema["type"] == "object"
        schemas = {t.name: t.input_schema for t in discovered.tools}
        delivery = schemas["meal_concierge_delivery"]["properties"]
        assert {"reconcile", "accept_current"} <= set(delivery["action"]["enum"])
        assert {"operation_id", "current_digest", "current_delivery_date"} <= delivery.keys()
        assert schemas["meal_concierge_checkout"]["properties"]["recovery"]["type"] == "boolean"
        assert "checkout_payment" in schemas["meal_concierge_checkout"]["properties"]
        assert "switch_payment" in schemas["meal_concierge_checkout"]["properties"]["action"]["enum"]
        assert "retire_attempt" in schemas["meal_concierge_checkout"]["properties"]["action"]["enum"]
        assert "review_retirement" in schemas["meal_concierge_checkout"]["properties"]["action"]["enum"]
        assert "retirement_review_digest" in schemas["meal_concierge_checkout"]["properties"]
        assert "repeat_purchase_approved" in schemas["meal_concierge_checkout"]["properties"]
        assert {"review_meny_order", "resolve_meny_order"} <= set(schemas["meal_concierge_checkout"]["properties"]["action"]["enum"])
        assert "meny_order_relation" in schemas["meal_concierge_checkout"]["properties"]
        assert "review_findings" in schemas["meal_concierge_checkout"]["properties"]["action"]["enum"]
        assert {"review_cursor", "meny_retry_authorized"} <= schemas["meal_concierge_checkout"]["properties"].keys()
        assert {"expected_checkout_digest", "owner_authorization"} <= schemas["meal_concierge_checkout"]["properties"].keys()
        order_properties = schemas["meal_concierge_orders"]["properties"]
        assert {"remove_prepare", "remove_confirm", "remove_reconcile"} <= set(order_properties["action"]["enum"])
        assert "items" in order_properties
        assert schemas["meal_concierge_catalog"]["required"] == ["action"]
        assert schemas["meal_concierge_catalog"]["properties"]["action"]["enum"] == ["products", "recipes", "usuals"]
        assert "mathem" in json.dumps(schemas["meal_concierge_email"]["properties"]["provider"])
        assert "clear" in schemas["meal_concierge_cart"]["properties"]["action"]["enum"]
        assert schemas["meal_concierge_cart"]["$defs"]["CartOperation"]["required"] == ["product_id", "quantity"]
        assert "adapt" in schemas["meal_concierge_recipe_discovery"]["properties"]["action"]["enum"]
        assert "recipe_ref" in schemas["meal_concierge_recipe_discovery"]["properties"]
        assert "changes" in schemas["meal_concierge_recipe_discovery"]["properties"]
        assert schemas["meal_concierge_recipes"]["properties"]["view_limit"]["maximum"] == 20
        assert "get" in schemas["meal_concierge_products"]["properties"]["action"]["enum"]
        assert "selection_mode" in schemas["meal_concierge_menu"]["$defs"]["PlannerInput"]["properties"]
        product_schema = schemas["meal_concierge_products"]
        menu_properties = schemas["meal_concierge_menu"]["properties"]
        assert "menu_ref" in menu_properties
        assert {"menu_id", "expected_revision", "allow_repeat_keys", "override_reason"}.isdisjoint(menu_properties)
        menu_schema = schemas["meal_concierge_menu"]
        canonical_ref = menu_schema["$defs"]["MenuRef"]
        assert canonical_ref["required"] == ["menu_id", "revision", "digest"]
        assert canonical_ref == product_schema["$defs"]["MenuRef"]
        assert menu_properties["menu_ref"]["anyOf"][0]["$ref"].endswith("/MenuRef")
        assert product_schema["properties"]["menu_ref"]["anyOf"][0]["$ref"].endswith("/MenuRef")
        planner_input = menu_schema["$defs"]["PlannerInput"]["properties"]
        assert {"week", "dates", "planning_mode", "period", "candidates", "cooldown_overrides"} <= set(planner_input)
        assert set(planner_input["planning_mode"]["enum"]) == {"ad_hoc", "weekly", "relative"}
        assert planner_input["days"]["items"] == {"maximum": 31, "minimum": 1, "type": "integer"}
        assert "remaining_days" in menu_properties
        assert "first_meal_date" in schemas["meal_concierge_checkout"]["properties"]
        assert menu_schema["$defs"]["PlanningPeriod"]["required"] == ["start_date", "end_date"]
        assert planner_input["dates"]["maxItems"] == 7
        assert planner_input["candidates"]["maxItems"] == 12
        assert planner_input["available_ingredients"]["maxItems"] == 32
        candidate_refs = {
            choice["$ref"].rsplit("/", 1)[-1]
            for choice in planner_input["candidates"]["items"]["anyOf"]
        }
        assert candidate_refs == {"PlannerRecipeCandidate", "PlannerDiscoveryCandidate"}
        assert menu_schema["$defs"]["PlannerRecipeCandidate"]["required"] == ["recipe_ref"]
        assert menu_schema["$defs"]["PlannerDiscoveryCandidate"]["required"] == ["discovery_ref"]
        leafy_fact_schema = menu_schema["$defs"]["LeafyGreenAssessment"]
        assert leafy_fact_schema["required"] == ["source", "assessment", "ingredient_indices", "basis"]
        assert leafy_fact_schema["properties"]["assessment"]["enum"] == ["substantial", "does_not_count", "unknown"]
        assert menu_schema["$defs"]["PlannerCandidateFacts"]["properties"]["leafy_green"]["$ref"].endswith("/LeafyGreenAssessment")
        assert menu_schema["$defs"]["AvailableIngredient"]["required"] == ["item"]
        assert {"start_date", "end_date", "week_start", "week_end"}.isdisjoint(planner_input)
        assert "cooldown_overrides" not in menu_properties
        assert menu_properties["planner_ref"]["anyOf"][0]["$ref"].endswith("/PlannerSaveRef")
        assert menu_properties["replan"]["anyOf"][0]["$ref"].endswith("/PreparedReplan")
        assert menu_schema["$defs"]["PreparedReplan"]["properties"]["source"]["$ref"].endswith("/MenuRef")
        assert product_schema["properties"]["planner_selection_ref"]["anyOf"][0]["$ref"].endswith("/PlannerSelectionRef")
        assert product_schema["properties"]["planner_ref"]["anyOf"][0]["$ref"].endswith("/PlannerSaveRef")
        assert product_schema["properties"]["continuation_mode"]["enum"] == ["extend", "replace", "reset", "refresh_stock"]
        assert product_schema["properties"]["stock_ref"]["anyOf"][0]["type"] == "string"
        assert product_schema["properties"]["product_plan_ref"]["anyOf"][0]["type"] == "string"
        assert product_schema["properties"]["candidate_approvals"]["anyOf"][0]["maxItems"] == 64
        stock_schema = product_schema["$defs"]["IngredientDecision"]
        assert stock_schema["required"] == ["source", "action"]
        assert stock_schema["properties"]["source"]["$ref"].endswith("/IngredientSource")
        assert stock_schema["properties"]["action"]["enum"] == ["have_all", "have_quantity", "include", "omit"]
        assert product_schema["$defs"]["IngredientSource"]["required"] == ["collection", "recipe_index", "ingredient_index"]
        assert product_schema["properties"]["include_recurring"]["anyOf"][0]["type"] == "boolean"
        approval_schema = product_schema["$defs"]["CandidateApproval"]
        assert approval_schema["required"] == ["requirement_id", "candidate_refs"]
        assert approval_schema["properties"]["semantic_authorization"]["$ref"].endswith("SemanticAuthorization")
        assert approval_schema["properties"]["shared_package"]["$ref"].endswith("SharedPackageAuthorization")
        assert approval_schema["properties"]["candidate_refs"]["minItems"] == 1
        assert approval_schema["properties"]["candidate_refs"]["maxItems"] == 5
        assert product_schema["$defs"]["SemanticAuthorization"]["properties"]["authorized_by"]["const"] == "current_user"
        shared_schema = product_schema["$defs"]["SharedPackageAuthorization"]
        assert shared_schema["properties"]["authorized_by"]["enum"] == ["agent", "current_user"]
        assert "authorized_by" not in shared_schema["required"]
        assert approval_schema["properties"]["selection_reason"]["maxLength"] == 600
        assert shared_schema["properties"]["requirement_ids"]["minItems"] == 2
        assert shared_schema["properties"]["requirement_ids"]["maxItems"] == 64
        for tool_name in (
            "meal_concierge_email_sender", "meal_concierge_recipe_delivery", "meal_concierge_cart",
        ):
            ref_schema = schemas[tool_name]["properties"]["menu_ref"]
            assert ref_schema["anyOf"][0]["$ref"].endswith("/MenuRef")
            assert schemas[tool_name]["$defs"]["MenuRef"] == canonical_ref
        status = await call(client, "status")
        marker = json.loads((root / "config.json").read_text())["household"]
        assert status["household"] == marker
        assert status["integration"]["server"]["name"] == root.name
        assert status["currency"] == "SEK"
        setup = await call(client, "setup", action="show")
        assert setup["configuration_required"] is True
        await call(client, "setup", action="apply", keep_current=True)
        setup = await call(client, "setup", action="show")
        assert setup["configuration_required"] is False
        await call(client, "profile", action="update", changes={"meals": {"portions": 3}})
        catalog = await call(client, "catalog", action="products", query="ägg")
        product = catalog["products"][0]
        assert product["provider"] == "mathem" and product["product_ref"] == 10
        await call(client, "product_favorites", action="add", product_id=str(product["product_id"]), product_name=product["name"], quantity=2)
        favorite = (await call(client, "product_favorites"))["product_favorites"][0]
        assert (favorite["product_id"], favorite["product_name"], favorite["quantity"]) == ("10", "Ägg", 2)
        adaptation_source = {
            "schema_version": 2, "name": "Synthetic cream and beans", "portions": 1,
            "ingredients": [
                {"item": "beans", "quantity": 100, "unit": "g",
                 "evidence": {key: {"basis": "estimate", "assumptions": "Measured drained beans."}
                              for key in ("quantity", "unit")}},
                {"item": "cream", "quantity": 100, "unit": "ml"},
            ],
            "steps": ["Simmer beans, then stir in cream."],
            "source": {"kind": "user", "relationship": "user_supplied"},
            "rights": {"storage": "full"},
        }
        source_saved = await call(client, "recipe_write", recipe=adaptation_source,
                                  idempotency_key="mc01-adapt-source")
        source_ref = {key: source_saved["recipe"][key] for key in ("id", "revision")}
        source_view = await call(client, "recipes", action="get", recipe_id=source_ref["id"],
                                 revision=source_ref["revision"], portions=2)
        assert source_view["original_portions"] == 1 and source_view["display_portions"] == 2
        adapted = await call(client, "recipe_discovery", action="adapt", recipe_ref=source_ref,
            recipe_digest=source_view["recipe_digest"], source_schema_version=source_view["source_schema_version"],
            portions=2, changes={"ingredients": [{"index": 1, "item": "unsweetened soy yogurt",
                "assumptions": "Use the same volume; stir in off heat to prevent splitting."}],
                "steps": ["Simmer beans; remove from heat and fold in soy yogurt."]})
        assert adapted["discovery_ref"]
        assert adapted["ingredients"]["items"][1]["item"] == "unsweetened soy yogurt"
        assert adapted["ingredients"]["items"][1]["quantity"] == {"numerator": 200, "denominator": 1}
        original_again = await call(client, "recipes", action="get", recipe_id=source_ref["id"])
        assert original_again["recipe_digest"] == source_view["recipe_digest"]
        assert original_again["ingredients"]["items"][1]["item"] == "cream"
        recipe = full_recipe("Synthetic ägg middag")
        recipe["ingredients"] = [{"raw": "8 stk ägg", "quantity": 8, "unit": "stk", "item": "ägg", "scalable": True}]
        saved = await call(client, "recipe_write", recipe=recipe, idempotency_key="mc01-recipe")
        ref = {"id": saved["recipe"]["id"], "revision": saved["recipe"]["revision"]}
        same = await call(client, "recipe_write", recipe=recipe, idempotency_key="mc01-recipe")
        assert same["recipe"]["id"] == ref["id"]
        fetched = await call(client, "recipes", action="get", recipe_id=ref["id"], revision=ref["revision"])
        assert fetched["recipe_ref"] == ref
        saved_menu = (await call(client, "menu", action="save", menu=menu("2026-W40", {"recipe_ref": ref})))["menu_ref"]
        menu_ref = {key: saved_menu[key] for key in ("menu_id", "revision", "digest")}
        plan = await call(client, "products", menu_ref=menu_ref)
        assert plan["menu_ref"] == menu_ref and plan["status"] == "needs_input"
        assert plan["progress"]["issue_count"] == 1, plan
        approval = {"requirement_id": plan["requirements"][0]["requirement_id"], "candidate_refs": [product["product_ref"]]}
        approved_plan = await call(client, "products", menu_ref=menu_ref, candidate_approvals=[approval])
        assert approved_plan["menu_ref"] == menu_ref
        assert approved_plan["requirements"][0]["candidate_approval"]["candidate_refs"] == [10]

        # A full 67-need internal plan exceeds the RPC cap. Only bounded
        # service-side pages cross the Unix and MCP transports.
        oversized_recipe = full_recipe("Oversized continuation transport")
        oversized_recipe["ingredients"] = [{
            "quantity": 6, "unit": "stk", "scalable": True,
            "item": f"wire-continuation-{index:02d} ägg " + "x" * 80,
        } for index in range(67)]
        oversized_saved = await call(client, "recipe_write", recipe=oversized_recipe,
                                      idempotency_key="mc01-oversized-continuation")
        oversized_ref = {key: oversized_saved["recipe"][key] for key in ("id", "revision")}
        oversized_menu = (await call(client, "menu", action="save",
            menu=menu("2026-W41", {"recipe_ref": oversized_ref}), menu_ref=menu_ref))["menu_ref"]
        menu_ref = {key: oversized_menu[key] for key in ("menu_id", "revision", "digest")}
        first = await call(client, "products", menu_ref=menu_ref)
        assert first["progress"]["requirement_count"] == 67
        assert first["progress"]["pending_search_count"] == 3
        first = await call(client, "products", **first["continue_arguments"])
        first_product_ref = first["product_plan_ref"]
        rows = list(first["requirements"])
        page = first
        while page["next_offset"] is not None:
            page = await call(client, "products", action="get", product_plan_ref=first_product_ref,
                              offset=page["next_offset"])
            rows.extend(page["requirements"])
        assert len(rows) == 67
        assert rows[0]["candidates"], rows[0]
        assert max(json.loads(line)["bytes"] for line in
                   (root / "internal-plan-sizes.jsonl").read_text().splitlines()) > 2 * 1024 * 1024, (root / "internal-plan-sizes.jsonl").read_text()
        approvals = [{"requirement_id": row["requirement_id"],
                      "candidate_refs": [row["candidates"][0]["product_ref"]],
                      "search_query": row["search_query"],
                      "package_count": 1, "quantity_basis": "One exact observed six-piece package."}
                     for row in rows]
        # Intentionally ignore a completed prepare response, as after lost
        # output/compaction; recover the rotated handle without provider calls.
        await call(client, "products", product_plan_ref=first_product_ref,
                   candidate_approvals=approvals[:48])
        before_get = (root / "provider.jsonl").read_text()
        recovered = await call(client, "products", action="get", menu_ref=menu_ref)
        assert recovered["product_plan_ref"] != first_product_ref
        assert recovered["progress"]["selected_count"] == 48
        assert (root / "provider.jsonl").read_text() == before_get
        stale = await call(client, "products", product_plan_ref=first_product_ref)
        assert stale["ok"] is False and "stale, unknown" in stale["error"], stale
        final = await call(client, "products", product_plan_ref=recovered["product_plan_ref"],
                           candidate_approvals=approvals[48:])
        assert final["status"] == "prepared", final
        applied = await call(client, "products", **final["apply_arguments"], cart_change_requested=True)
        assert applied["status"] == "validating" and not applied["cart_changed"], applied
        applied = await call(client, "products", **applied["continue_arguments"])
        assert applied["applied"], applied
        cart = await call(client, "cart")
        assert cart["cart_digest"]
        cleared_large = await call(client, "cart", action="clear", cart_digest=cart["cart_digest"])
        assert cleared_large["cleared"], cleared_large
        # Three ordinary domain rejections must not look like three broken MCP
        # calls to clients that disable a server after repeated tool errors.
        for tool, arguments, message in (
            ("products", {"menu_ref": {**menu_ref, "revision": menu_ref["revision"] + 1}}, "stale"),
            ("profile", {"action": "update", "changes": {"meals": {"portions": 0}}}, "portion"),
            ("checkout", {"action": "prepare", "recovery": True, "checkout_payment": {"method": "saved_card"}}, "No original dispatched checkout"),
        ):
            rejected = await call(client, tool, **arguments)
            assert rejected["ok"] is False and rejected["status"] == "rejected", rejected
            assert message in rejected["error"], rejected
        assert (await call(client, "status"))["household"] == marker
        assert (await call(client, "profile"))["profile"]["meals"]["portions"] == 3
        schema_error = await client.call_tool("meal_concierge_catalog", {"action": "invalid"})
        assert schema_error.is_error, schema_error
        denied = await call(client, "products", action="apply")
        assert denied["applied"] is False and "request" in denied["reason"]
        await call(client, "cart", action="change", operations=[{"productId": "10", "quantity": 2}])
        manual = await call(client, "checkout", action="prepare")
        assert manual["manual_checkout_required"] and not manual["confirmed"] and manual["currency"] == "SEK"
        page = await call(client, "checkout", action="review_findings", confirmation_id=manual["manual_review_id"])
        assert page["total"] == len(manual["summary"]["dietary_assessment"]["findings"]), page
        assert page["next_offset"] is None
        assert page["assessment_digest"] == manual["summary"]["dietary_assessment"]["assessment_digest"]
        observed = await call(client, "cart", action="get")
        cleared = await call(client, "cart", action="clear", cart_digest=observed["cart_digest"])
        assert cleared["cleared"]
        await call(client, "product_favorites", action="remove", product_id="10")
        print(json.dumps({"sdk": "passed", "protocol": initialized.protocol_version, "tools": len(expected), "identity": marker}), flush=True)

    async with session(root, killable=True) as (client, _):
        reconnected = await call(client, "menu")
        assert reconnected["menu_ref"] == menu_ref
        profile = await call(client, "profile")
        assert profile["profile"]["meals"]["portions"] == 3
        (root / "hold").touch()
        pending = asyncio.create_task(client.call_tool("meal_concierge_cart", {"action": "change", "operations": [{"productId": "10", "quantity": 1}]}))
        await wait_file(root / "dispatched")
        # Kill only this probe's stdio bridge after confirmed dispatch. Do not
        # mistake any timeout for provider success, or retry the lost mutation.
        await asyncio.sleep(1)
        assert not pending.done()
        os.kill(int((root / "bridge.pid").read_text()), signal.SIGKILL)
        from mcp.shared.exceptions import MCPError
        try:
            await pending
        except MCPError as exc:
            assert "closed" in str(exc).lower(), exc
        else:
            raise AssertionError("disconnected MCP call unexpectedly succeeded")
        (root / "release").touch()

    async with session(root) as (client, _):
        # Application completion, not the disconnected client's exception,
        # establishes the actual result. A read/reconcile never redispatches.
        async with asyncio.timeout(10):
            while True:
                records = [json.loads(line) for line in (root / "application.jsonl").read_text().splitlines()]
                if any(r["request"].get("operations") == [{"productId": "10", "quantity": 1}] for r in records):
                    break
                await asyncio.sleep(0.02)
        assert process.poll() is None
        cart = await call(client, "cart")
        assert cart["lines"]["items"][0]["quantity"] == 1
        await call(client, "cart", action="reconcile_change")
        writes = [json.loads(line) for line in (root / "provider.jsonl").read_text().splitlines() if json.loads(line)["tool"] == "manipulate_cart"]
        assert len(writes) == 5, writes
        assert (await call(client, "status"))["household"] == marker
        await call(client, "profile", action="reset", paths=["meals.portions"])
        print(json.dumps({"reconnect": "same service/menu/profile", "interruption": "bridge killed after dispatch; Application completed once; no retry", "provider_writes": len(writes)}), flush=True)

    # A working stdio bridge with an unreachable Unix service remains an MCP
    # error, never a normal business rejection or a successful health check.
    async with session(root, socket=root / "missing.sock") as (client, _):
        unavailable = await client.call_tool("meal_concierge_status", {})
        assert unavailable.is_error, unavailable
        assert unavailable.structured_content is None, unavailable


async def provider_diagnostic_checks(root):
    """Actual adapter subprocess -> service Unix RPC -> SDK stdio, including saved pages."""
    from test_meal_concierge_recipes import full_recipe, menu
    from test_meny_provider_diagnostics import SECRET

    async with session(root) as (client, _):
        await call(client, 'setup', action='apply', keep_current=True)
        failed = await call(client, 'catalog', action='products', query='wire-diagnostic')
        assert failed['ok'] is False and failed['status'] == 'rejected', failed
        safe = failed['provider_failure']
        assert safe == {'provider': 'meny', 'class': 'client_read_failed',
                        'source': 'adapter_json_error', 'phase': 'adapter_invocation',
                        'daemon_request_ending': 'unknown'}, failed
        assert 'synthetic-secret' not in json.dumps(failed) and SECRET not in json.dumps(failed)
        # The standalone JSON client must preserve the same closed diagnostic.
        for query, expected in (('wire-diagnostic', safe), ('wire-invalid-metadata', None)):
            cli = subprocess.run(
                [sys.executable, '-S', '-P', str(CORE / 'cli.py')],
                input=json.dumps({'operation': 'catalog', 'action': 'products', 'query': query}),
                text=True, capture_output=True, timeout=15,
                env={'PATH': os.defpath, 'HOME': str(root),
                     'MEAL_CONCIERGE_SOCKET': str(root / 'service.sock')},
            )
            assert cli.returncode == 1, cli.stderr + cli.stdout
            rejected = json.loads(cli.stdout)
            assert rejected['ok'] is False and rejected.get('provider_failure') == expected, rejected
            assert 'synthetic-secret' not in cli.stdout and SECRET not in cli.stdout
        invalid = await call(client, 'catalog', action='products', query='wire-invalid-metadata')
        assert invalid['ok'] is False and 'provider_failure' not in invalid
        assert 'synthetic-secret' not in json.dumps(invalid)
        empty = await call(client, 'catalog', action='products', query='wire-empty')
        assert empty['products'] == [] and empty['scope']['returned'] == 0, empty
        assert 'provider_failure' not in empty and empty.get('ok') is not False
        value = full_recipe('Synthetic diagnostic shopping')
        value['ingredients'] = [{'item': f'diagnostic ingredient {i}', 'quantity': 6, 'unit': 'stk'}
                                for i in range(12)]
        saved = await call(client, 'recipe_write', recipe=value, idempotency_key='diagnostic-recipe')
        ref = {key: saved['recipe'][key] for key in ('id', 'revision')}
        menu_ref = (await call(client, 'menu', action='save',
                              menu=menu('2026-W40', {'recipe_ref': ref})))['menu_ref']
        (root / 'diagnostic-mode').touch()
        plan = await call(client, 'products', action='prepare', menu_ref=menu_ref,
                          include_recurring=False, limit=5)
        assert plan['status'] == 'needs_input' and plan['progress']['requirement_count'] == 12, plan
        for row in plan['requirements']:
            assert row['issues'][0]['provider_failure'] == safe, row
            assert row['candidates'] == [], row
        recovered_ref = plan['product_plan_ref']
        reads = (root / 'diagnostic-invocations').read_text().splitlines()
        assert len(reads) == 16, reads  # Two MCP + two CLI failures and twelve ingredient reads.
        before = len((root / 'application.jsonl').read_text().splitlines())
        page = await call(client, 'products', action='get', product_plan_ref=recovered_ref,
                          section='issues', limit=5)
        issues = list(page['issues'])
        while page['next_offset'] is not None:
            page = await call(client, 'products', action='get', product_plan_ref=recovered_ref,
                              section='issues', offset=page['next_offset'], limit=5)
            issues.extend(page['issues'])
        assert len(issues) == 12 and all(issue['provider_failure'] == safe for issue in issues)
        assert all(issue['reason'] == 'provider_search_unavailable_or_scope_changed' for issue in issues)
        assert 'synthetic-secret' not in json.dumps(issues)
        records = [json.loads(line) for line in (root / 'application.jsonl').read_text().splitlines()[before:]]
        assert all(record['request'].get('action') == 'get'
                   for record in records if record['request']['operation'] != 'health')
        assert (root / 'diagnostic-invocations').read_text().splitlines() == reads
        assert (await call(client, 'menu'))['menu_ref'] == menu_ref
        assert (await call(client, 'cart'))['lines']['items'] == []

    # A fresh bridge recovers the same durable issue page without repeating provider reads.
    async with session(root) as (client, _):
        recovered = await call(client, 'products', action='get', product_plan_ref=recovered_ref,
                               section='issues', limit=5)
        assert recovered['issues'][0]['provider_failure'] == safe
        assert (root / 'diagnostic-invocations').read_text().splitlines() == reads
    print(json.dumps({'provider_diagnostics': 'subprocess/Unix/SDK rejection, empty catalog, persisted paged issues passed'}), flush=True)


def cli_checks(root, service):
    """Real standalone JSON process: no site-packages, same service contract."""
    from test_meal_concierge_recipes import full_recipe
    env = {"PATH": os.defpath, "HOME": str(root), "MEAL_CONCIERGE_SOCKET": str(root / "service.sock")}
    command = [sys.executable, "-S", "-P", str(CORE / "cli.py")]

    def invoke(request, expected=0):
        raw = request if isinstance(request, str) else json.dumps(request)
        result = subprocess.run(command, input=raw, text=True, capture_output=True, env=env, timeout=15)
        assert result.returncode == expected, result.stderr + result.stdout
        return json.loads(result.stdout)

    marker = json.loads((root / "config.json").read_text())["household"]
    assert invoke({"operation": "status"})["result"]["household"] == marker
    assert invoke("{", 2)["dispatched"] is False
    invalid = invoke({"operation": "profile", "action": "update", "changes": {"meals": {"portions": 0}}}, 1)
    assert "portions" in invalid["error"] and "outcome" not in invalid
    request = {"operation": "recipes", "action": "save", "recipe": full_recipe("MC02 CLI"), "idempotency_key": "mc02-cli-1"}
    first = invoke(request)["result"]["recipe"]
    repeated = invoke(request)["result"]["recipe"]
    assert (first["id"], first["revision"]) == (repeated["id"], repeated["revision"])
    request["recipe"]["name"] = "conflicting content"
    assert "idempotency" in invoke(request, 1)["error"]
    ref = invoke({"operation": "recipes", "action": "get", "recipe_id": first["id"], "revision": first["revision"]})
    assert ref["result"]["recipe"]["id"] == first["id"]
    (root / "hold").touch()
    pending = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        pending.stdin.write(json.dumps({"operation": "cart", "action": "change", "operations": [{"productId": "10", "quantity": 1}]}).encode())
        pending.stdin.close()
        deadline = time.monotonic() + 10
        while not (root / "dispatched").exists():
            assert pending.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        pending.kill()
        pending.wait(timeout=5)
        (root / "release").touch()
        deadline = time.monotonic() + 10
        while True:
            rows = [json.loads(line) for line in (root / "application.jsonl").read_text().splitlines()]
            if any(r["request"].get("operations") == [{"productId": "10", "quantity": 1}] for r in rows):
                break
            assert time.monotonic() < deadline, "provider completion was not observed"
            time.sleep(0.02)
        from core import cart_summary
        assert cart_summary(invoke({"operation": "cart", "action": "get"})["result"])["items"][0]["quantity"] == 1
        invoke({"operation": "cart", "action": "reconcile_change"})
        writes = [json.loads(line) for line in (root / "provider.jsonl").read_text().splitlines() if json.loads(line)["tool"] == "manipulate_cart"]
        assert len(writes) == 1
        assert service.poll() is None
    finally:
        if pending.poll() is None:
            pending.kill()
            pending.wait(timeout=5)
    print(json.dumps({"cli": "passed without site-packages", "lost_response": "one write, read/reconcile, no retry", "exact_key_ref_error": "passed"}), flush=True)


def codex_check(root, executable):
    version = subprocess.check_output([executable, "--version"], text=True).strip()
    server = {"command": sys.executable, "args": ["-I", str(CORE / "mcp_server.py")],
              "env": {"MEAL_CONCIERGE_SOCKET": str(root / "service.sock"), "HOME": str(root)},
              "required": True, "enabled_tools": ["meal_concierge_status", "meal_concierge_profile"],
              "default_tools_approval_mode": "approve"}
    # Build TOML inline tables, without a shell or persistent config mutation.
    def toml(value):
        if isinstance(value, dict):
            return "{" + ",".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
        return json.dumps(value)
    args = [executable, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "-C", str(root),
            "--json", "-c", "mcp_servers=" + toml({"mc01": server}), "-c", "features.shell_tool=false",
            "-c", "features.apps=false", "-c", "features.plugins=false",
            "Use the mc01 MCP tools to call meal_concierge_status once and meal_concierge_profile with action=show once. "
            "This is an authorized disposable synthetic test. Report the exact household marker returned by the tools. "
            "Do not read files, use other tools, change settings, or perform external actions."]
    before = len((root / "application.jsonl").read_text().splitlines())
    result = subprocess.run(args, text=True, capture_output=True, timeout=180)
    (root / "codex.jsonl").write_text(result.stdout)
    (root / "codex.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    completed = [e["item"] for e in events if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "mcp_tool_call"]
    marker = json.loads((root / "config.json").read_text())["household"]
    assert any(c.get("tool") == "meal_concierge_status" and marker in json.dumps(c.get("result")) and c.get("status") == "completed" for c in completed), result.stdout
    assert any(c.get("tool") == "meal_concierge_profile" and c.get("status") == "completed" for c in completed), result.stdout
    recorded = [json.loads(line) for line in (root / "application.jsonl").read_text().splitlines()[before:]]
    for entry in completed:
        assert entry["server"] == "mc01" and entry["error"] is None
        assert any(r["request"]["operation"] == entry["tool"].removeprefix("meal_concierge_")
                   and r["result"] == (entry["result"].get("structured_content") or json.loads(entry["result"]["content"][0]["text"])) for r in recorded), entry
    print(json.dumps({"client": version, "command": args[:-1], "mcp_calls": completed, "test_instance": marker}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--bridge", type=Path)
    parser.add_argument("--codex", help="path to an already authenticated Codex executable")
    args = parser.parse_args()
    if args.serve:
        serve(args.serve)
    elif args.bridge:
        isolated_runtime()
        (args.bridge / "bridge.pid").write_text(str(os.getpid()))
        runpy.run_path(str(CORE / "mcp_server.py"), run_name="__main__")
    else:
        print(json.dumps(isolated_runtime()), flush=True)
        sys.addaudithook(no_external_network)
        with household("none") as (root, process):
            asyncio.run(no_store_checks(root))
        for provider in ("oda", "meny", "mathem"):
            with household(provider) as (root, process):
                asyncio.run(connected_store_checks(root, provider))
        with household() as (root, process):
            asyncio.run(sdk_checks(root, process))
            if args.codex:
                codex_check(root, args.codex)
        with household() as (root, process):
            cli_checks(root, process)
        with household() as (root, process):
            asyncio.run(provider_diagnostic_checks(root))


if __name__ == "__main__":
    main()

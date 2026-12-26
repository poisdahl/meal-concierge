"""Read a saved planning menu and build an Oda merchandise review."""
from collections import Counter
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
import re

import hosted_oda
import install
import menu_planning as mp
from on_demand import MAX_HOUSEHOLD_STATE, _private_directory, _read_file, _json
from planner import saved_menu_minimum_evaluation
from product_observations import _display_text, _oda_boil_in_bag_multipack, _oda_ore, parse_package
from product_planner import MAX_REQUIREMENTS, build_product_plan, ingredient_search, menu_requirements, selected_measured_requirements
from runtime_ownership import file_lock
from shopping_lists import build_list, effective_ingredient_decisions


SEARCH_BATCH_SIZE = 8
MAX_BASELINE_LINES = 64
MAX_PACKAGES = 192
REVIEW_ACTIONS = {"menu": "get", "shopping_list": "get", "profile": "show"}
_registered_reader = ContextVar("registered_oda_planning_reader", default=None)


@contextmanager
def registered_source(binding, previous=None):
    """Keep an enrolled plan locked until the Library has witnessed the ordinary operation."""
    with ExitStack() as locks:
        state = None

        def read(home):
            nonlocal state
            if not isinstance(binding, dict) or binding.get("home") != home:
                raise ValueError("use the exact store-free planning home enrolled in the original Library file")
            if state is None:
                with ExitStack() as checking:
                    meta, settings, candidate = checking.enter_context(planning_household(home, None))
                    if planning_identity(meta, settings) != binding:
                        raise ValueError("the planning installation enrolled in the original Library file changed")
                    verify_planning_lineage(meta, candidate, previous)
                    locks.enter_context(checking.pop_all())
                    state = candidate
            return state

        token = _registered_reader.set((binding, read))
        try:
            yield
        finally:
            _registered_reader.reset(token)


@contextmanager
def planning_household(home, workspace):
    if not isinstance(home, str):
        raise ValueError("provide the original store-free planning home")
    directory = Path(home)
    if (not directory.is_absolute() or str(directory) != home
            or workspace is not None and (directory == workspace or not directory.is_relative_to(workspace))
            or directory.resolve(strict=True) != directory):
        raise ValueError("use the original planning home in this Dot workspace")
    _private_directory(directory)
    with file_lock(directory / ".installer.lock"):
        meta = install.completed_manifest(directory)
        try:
            root = Path(meta["code_root"])
            release = Path(meta["release"])
            paths = {key: Path(meta["paths"][key]) for key in ("state", "config")}
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("the original planning installation manifest is invalid") from exc
        if (meta.get("manager") != "external" or meta.get("home") != home
                or not root.is_absolute() or root.resolve(strict=True) != root
                or workspace is not None and not root.is_relative_to(workspace)
                or read_private_json(root / "owner.json", 16384).get("home") != home
                or (root / "current").resolve(strict=True) != release.resolve(strict=True)
                or any(not path.is_relative_to(directory) or path.resolve(strict=True) != path for path in paths.values())):
            raise ValueError("the original planning installation or ownership changed")
        settings = read_private_json(paths["config"], 16384)
        if settings.get("provider") != "none":
            raise ValueError("select the original store-free planning household")
        if workspace is None:
            from foreground import original_path

            socket_path = meta["paths"].get("socket")
            if not isinstance(socket_path, str):
                raise ValueError("the original planning installation has no private service socket path")
            socket = Path(socket_path)
            if (release.parent != root or release.resolve(strict=True) != release
                    or root.is_relative_to(directory) or directory.is_relative_to(root)
                    or meta["paths"].keys() - {"config", "state", "socket", "maintenance"}
                    or meta["paths"].get("maintenance", str(directory / "maintenance.json")) != str(directory / "maintenance.json")
                    or socket == directory or not socket.is_relative_to(directory) or socket.resolve() != socket):
                raise ValueError("enroll a separate original store-free installation with private household paths")
            # Ownership locks follow the database and state paths. Validate both
            # files before acquiring those locks for the expressly enrolled home.
            original_path(paths["state"] / "state.json")
            original_path(paths["state"] / "recipes.sqlite3")
        with install.data_ownership(meta):
            _private_directory(paths["state"])
            state = read_private_json(paths["state"] / "state.json", MAX_HOUSEHOLD_STATE)
            if state.get("provider") != "none" or workspace is None and state.get("household") != settings.get("household"):
                raise ValueError("select the original store-free planning household")
            yield meta, settings, state


def planning_identity(meta, settings):
    from hosted_oda_library import PORTABLE_BUILD, build_identity

    verified = install.candidate_identity(Path(meta["release"]))
    declared = meta.get("runtime_identity")
    required = {"source_commit", "source_modified", "source_sha256", "installed_runtime_sha256", "dependencies_sha256"}
    if (not isinstance(declared, dict) or not required <= declared.keys()
            or any(key not in verified or verified[key] != value for key, value in declared.items())
            or not isinstance(settings.get("household"), str) or not settings["household"]):
        raise ValueError("the original planning installation build or household is unavailable")
    build = build_identity(verified)
    return {"home": meta["home"], "installation_sha256": install.program_baseline(meta),
            "household_sha256": mp.digest(settings["household"]),
            "portable_program_sha256": mp.digest({key: build[key] for key in PORTABLE_BUILD})}


def bind_registered_source(home):
    """Pin the selected store-free household even when it has yet to save a menu."""
    with planning_household(home, None) as (meta, settings, _):
        return planning_identity(meta, settings)


@contextmanager
def upgraded_planning_source(journal):
    """Keep the enrolled planning household locked through the shopping file replacement."""
    source = journal["planning_source"]
    if source is None:
        yield None, None
        return
    proof = journal.get("planning_checkpoint")
    with ExitStack() as locks:
        try:
            meta, settings, state = locks.enter_context(planning_household(source["home"], None))
        except FileNotFoundError as exc:
            if proof and not journal.get("planning_checkpoint_stale"):
                raise ValueError("the enrolled planning home is unavailable; reopen this Oda file with library-shopping-bind "
                                 "on its last active shopping build using the original key and Library checkpoint. Restore "
                                 "the verified planning backup on its enrolled planning build, run restore_planning, "
                                 "then retry the upgrade") from exc
            raise ValueError("the enrolled planning home is unavailable and has no current portable checkpoint; "
                             "recover the original planning installation and its receipts at the enrolled path, then "
                             "retry the upgrade with the same Oda file and key") from exc
        identity = planning_identity(meta, settings)
        verify_planning_lineage(meta, state, proof)
        if identity["household_sha256"] != source["household_sha256"]:
            raise ValueError("recover the original enrolled planning household before upgrading Oda")
        refreshed = None
        if (proof and not journal.get("planning_checkpoint_stale")
                and proof["portable_program_sha256"] == source["portable_program_sha256"]
                and proof["menu_sha256"] == mp.digest(state.get("menu"))):
            try:
                candidate = portable_planning_evidence(meta, settings, state, identity,
                                                      proof["save"]["request_id"], proof["read"]["request_id"])
            except ValueError:
                # An updated planner can reject this menu under current dietary
                # settings. Its old receipts still establish lineage, not approval.
                candidate = None
            if candidate == {**proof, "portable_program_sha256": identity["portable_program_sha256"]}:
                refreshed = candidate
        if (identity != source and refreshed is None
                and not install.has_dots_planning_lineage(meta, source["installation_sha256"])
                and install.prior_dots_rollback_baseline(meta) != source["installation_sha256"]):
            raise ValueError("the original enrolled planning update history could not be verified; recover its installer "
                             "records or reopen its original planning installation and menu receipts before retrying "
                             "the upgrade with the same Oda file and key")
        yield identity, refreshed


def menu_receipt_digest(directory, identifier, action, reference):
    from foreground import read_receipt, request_id

    record = read_receipt(directory, request_id(identifier)) or {}
    response, build = record.get("response"), record.get("build")
    if not isinstance(response, dict) or not isinstance(build, dict) or not isinstance(response.get("result"), dict):
        raise ValueError("use a completed original foreground menu receipt")
    result = response["result"]
    menu = result.get("menu")
    reported = [{key: menu.get(key) for key in reference}] if isinstance(menu, dict) else []
    if "menu_ref" in result:
        reported.append(result["menu_ref"])
    if (record.get("operation") != "menu" or record.get("action") != action
            or type(record.get("exit_code")) is not int or record["exit_code"] != 0 or response.get("ok") is not True
            or build.get("source_modified") is not False or not re.fullmatch(r"[0-9a-f]{40}", str(build.get("source_commit")))
            or not reported or any(item != reference for item in reported)):
        raise ValueError("use the original completed menu save and read receipts for the exact current menu")
    return {"request_id": identifier, "receipt_sha256": mp.digest(record)}


def ready_menu_ledger(meta):
    from foreground import receipt_directory

    directory = Path(meta["paths"]["state"])
    receipts = receipt_directory(directory)
    marker = read_private_json(directory / ".foreground-receipts.json", 16384)
    if marker.get("phase") != "ready":
        raise ValueError("recover the original ready planning receipt ledger")
    return receipts, marker["ledger_id"]


def planning_context_digest(source):
    return mp.digest({key: source[key] for key in ("menu_ref", "list_ref", "stock_ref", "context_sha256")})


def planning_review_request(operation):
    return {"operation": operation, "action": REVIEW_ACTIONS[operation], "response_view": "full"}


def verify_planning_lineage(meta, state, previous):
    if previous is None:
        return
    receipts, ledger_id = ready_menu_ledger(meta)
    reference = previous["menu_ref"]
    if ledger_id != previous["ledger_id"] or any(
            menu_receipt_digest(receipts, previous[kind]["request_id"], action, reference) != previous[kind]
            for kind, action in (("save", "save"), ("read", "get"))):
        raise ValueError("the planning household lacks its last witnessed original menu receipts")
    current = state.get("menu") or {}
    previous_id = reference["menu_id"]
    if current.get("menu_id") == previous_id:
        revision = current.get("revision")
        if (type(revision) is not int or revision < reference["revision"]
                or revision == reference["revision"] and current.get("digest") != reference["digest"]):
            raise ValueError("the planning household predates or conflicts with its last witnessed menu revision")
    elif not isinstance(state.get("recipe_usage", {}).get(previous_id), dict):
        history = state.get("menu_planning", {}).get("history", {})
        retained = history.get(mp.lock_key(reference)) or {}
        if any(retained.get(key) != value for key, value in reference.items()):
            raise ValueError("recover the planning history for the last witnessed menu before using another menu")


def portable_planning_evidence(meta, settings, state, identity, save_id, read_id):
    receipts, ledger_id = ready_menu_ledger(meta)
    if save_id == read_id:
        raise ValueError("use two distinct menu receipts from the original ready foreground ledger")
    context = planning_inputs(state, meta["home"])["binding"]
    reference = context["menu_ref"]
    return {"format": 1, "portable_program_sha256": identity["portable_program_sha256"],
            "config_sha256": mp.digest(settings), "ledger_id": ledger_id,
            **{key: value for key, value in context.items() if key != "home"},
            "menu_sha256": mp.digest(state["menu"]),
            "save": menu_receipt_digest(receipts, save_id, "save", reference),
            "read": menu_receipt_digest(receipts, read_id, "get", reference)}


@contextmanager
def planning_checkpoint(binding, home, save_id, read_id, *, previous=None, review_reads=None):
    if not isinstance(binding, dict) or binding.get("home") != home:
        raise ValueError("checkpoint the store-free planning home enrolled in this registration")
    with planning_household(home, None) as (meta, settings, state):
        identity = planning_identity(meta, settings)
        if identity != binding:
            raise ValueError("the enrolled planning installation changed before its checkpoint")
        verify_planning_lineage(meta, state, previous)
        proof = portable_planning_evidence(meta, settings, state, identity, save_id, read_id)
        if review_reads:
            from foreground import read_receipt

            receipts, _ = ready_menu_ledger(meta)
            for operation, identifier in review_reads.items():
                request = planning_review_request(operation)
                record = read_receipt(receipts, identifier) or {}
                response = record.get("response") or {}
                if (record.get("input_sha256") != mp.digest({"request": request, "outputs": {}})
                        or record.get("operation") != operation or record.get("action") != request["action"]
                        or record.get("exit_code") != 0 or response.get("ok") is not True):
                    raise ValueError("complete the freshly issued menu, shopping list and profile reads in the original home")
                result = response.get("result") or {}
                if operation == "profile" and result.get("profile") != state.get("profile"):
                    raise ValueError("the planning profile changed since the fresh review")
                if operation == "shopping_list" and (result.get("list_ref") != proof["list_ref"]
                        or result.get("menu_ref") != proof["menu_ref"]
                        or (result.get("stock_check") or {}).get("stock_ref") != proof["stock_ref"]):
                    raise ValueError("the menu, shopping list or stock changed since the fresh review")
        yield proof


@contextmanager
def restored_planning_source(binding, checkpoint, home, save_id, read_id):
    if not isinstance(binding, dict) or not isinstance(checkpoint, dict):
        raise ValueError("recover the original witnessed planning checkpoint before replacing its home")
    with planning_household(home, None) as (meta, settings, state):
        identity = planning_identity(meta, settings)
        if (identity["household_sha256"] != binding["household_sha256"]
                or portable_planning_evidence(meta, settings, state, identity, save_id, read_id) != checkpoint):
            raise ValueError("the restored planning program, household, menu, list, stock, profile or original receipts changed")
        yield identity


@contextmanager
def source(home, workspace, selected_requirement_ids=None, expected_binding=None):
    registered = _registered_reader.get()
    if registered is not None:
        _, read = registered
        yield menu_source(read(home), home, selected_requirement_ids, expected_binding)
        return
    with planning_household(home, workspace) as (_, _, state):
        yield menu_source(state, home, selected_requirement_ids, expected_binding)


def checkout_profile():
    """Only a registered planning household can supply rules for an Oda checkout."""
    from core import validate_profile

    registered = _registered_reader.get()
    if registered is None or registered[0] is None:
        return None
    binding, read = registered
    profile = read(binding["home"]).get("profile")
    if not isinstance(profile, dict):
        raise ValueError("restore the original planning household profile before checkout")
    validate_profile(profile)
    return profile


def read_private_json(path, maximum):
    if path.lstat().st_mode & 0o077:
        raise ValueError("the original planning household files must be private")
    value = _json(_read_file(path, maximum))
    if not isinstance(value, dict):
        raise ValueError("the original planning household file must contain a JSON object")
    return value


def planning_inputs(state, home):
    menu = state.get("menu")
    if not menu:
        raise ValueError("save a menu before preparing Oda shopping")
    current = build_list(state)
    profile = state.get("profile") or {}
    minimums = saved_menu_minimum_evaluation(menu, profile)
    if (minimums.get("enforced_status", minimums.get("status")) != "pass"
            and (minimums.get("complete_menu") or menu.get("weekly_plan_complete") is True)):
        raise ValueError("the saved weekly menu must satisfy its dietary minimums")
    stock = current["stock_check"]
    shopping = mp.shopping_menu(menu, state=state)
    binding = {"home": home, "menu_ref": current["menu_ref"], "list_ref": current["list_ref"],
               "stock_ref": stock["stock_ref"], "context_sha256": mp.digest({"shopping": shopping, "profile": profile})}
    return {"binding": binding, "menu": shopping, "profile": profile, "stock": stock,
            "extra_count": sum(row["kind"] == "extra" for row in current["items"])}


def menu_source(state, home, selected_requirement_ids=None, expected_binding=None):
    context = planning_inputs(state, home)
    if expected_binding is not None and context["binding"] != expected_binding:
        raise ValueError("the saved menu, shopping list, stock or household profile changed; review a new plan")
    stock = context.pop("stock")
    extras = context.pop("extra_count")
    decisions, _ = effective_ingredient_decisions(state, state["menu"])
    requirements, unresolved = menu_requirements(context["menu"], ingredient_decisions=decisions)
    if selected_requirement_ids is not None:
        selected = selected_measured_requirements(requirements, selected_requirement_ids)
        context["selection_summary"] = {
            "selected_measured_rows": len(selected), "excluded_measured_rows": len(requirements) - len(selected),
            "excluded_unmeasured_rows": len(unresolved), "excluded_extra_rows": extras,
        }
        requirements = selected
        context["selected_requirement_ids"] = selected_requirement_ids
    elif unresolved:
        raise ValueError("Resolve the saved list's missing amounts or units before preparing Oda shopping")
    if not requirements:
        raise ValueError("The saved menu has no remaining shopping requirements")
    if len(requirements) > MAX_REQUIREMENTS:
        raise ValueError("The saved list is too large for one verified Oda cart review")
    unanswered = [{key: row[key] for key in ("requirement_id", "item", "unit", "status", "pantry",
                                          "accepted_pantry_assumption")}
                  | {"remaining_quantity": row.get("remaining_quantity")}
                  for row in stock["items"] if row["status"] in {"unanswered", "partial"}
                  and (selected_requirement_ids is None or row["requirement_id"] in selected_requirement_ids)]
    return {**context, "requirements": requirements,
            "decisions": decisions, "unanswered_stock": unanswered}


def produce_query(query):
    # For these fresh roots, grating is done in the kitchen. Keep processed
    # products, blends and preparations such as ground ginger distinct.
    match = re.fullmatch(r"(?:(?:finrevet|revet|grovrevet) )?(?:ferske? )?(ingefær|gulrot|gulrøtter|pepperrot)", query)
    if not match:
        return query
    root = match.group(1)
    return "gulrot" if root == "gulrøtter" else root


def observed_ingredient(row, views):
    query = ingredient_search(row["item"], "oda")
    # An in-progress operation may have issued the original preparation wording.
    return views[query] if query in views else views[produce_query(query)]


def search_arguments(context):
    queries = dict.fromkeys(produce_query(ingredient_search(row["item"], "oda")) for row in context["requirements"])
    return {"queries": list(queries), "page": 1, "size": 5}


def search_batches(arguments):
    queries = arguments["queries"]
    return [{**arguments, "queries": queries[start:start + SEARCH_BATCH_SIZE]}
            for start in range(0, len(queries), SEARCH_BATCH_SIZE)]


def candidates(context, views):
    rows = []
    for row in context["requirements"]:
        view = observed_ingredient(row, views)
        rows.append({"requirement_id": row["requirement_id"], "ingredient": row["item"],
                     "required": row["quantity"], "unit": row["unit"], "has_more": view["scope"]["has_more"],
                     "products": [{key: product[key] for key in ("product_id", "name", "availability", "display")}
                                  for product in view["products"]]})
    return rows


def quote(context, views, choices):
    binding = context["binding"]
    observed = {row["requirement_id"]: observed_ingredient(row, views) for row in context["requirements"]}
    if not isinstance(choices, dict) or choices.keys() != observed.keys():
        raise ValueError("select one observed Oda product for each measured requirement")
    approvals, selected = [], {}
    for ref, choice in choices.items():
        extra = {}
        if isinstance(choice, dict):
            if choice.keys() != {"product_id", "package_count", "quantity_basis"}:
                raise ValueError("a package estimate needs its product, count and quantity basis")
            product_id = choice["product_id"]
            extra = {key: choice[key] for key in ("package_count", "quantity_basis")}
            if not isinstance(extra["quantity_basis"], str) or not extra["quantity_basis"].isprintable():
                raise ValueError("use a plain-text quantity basis for the package estimate")
        else:
            product_id = choice
        if type(product_id) is not int or not 0 < product_id <= 2**53 - 1:
            raise ValueError("select one observed Oda product for each measured requirement")
        selected[ref] = product_id
        approvals.append({"requirement_id": ref, "candidate_refs": [product_id], **extra})
    plan = build_product_plan(
        provider="oda", binding={key: value for key, value in binding.items() if key != "home"},
        menu=context["menu"], observations=observed,
        selected_requirement_ids=context.get("selected_requirement_ids"),
        candidate_approvals=approvals,
        dietary_profile=context["profile"], ingredient_decisions=context["decisions"], price_mode="estimate",
    )
    if plan["status"] != "prepared":
        issues = [f"{issue.get('item', 'ingredient')} ({issue['reason']})" for issue in plan["unresolved_requirements"]]
        raise ValueError("Oda could not prepare the reviewed packages: " + ", ".join(issues))
    requirements = {row["requirement_id"]: row for row in plan["requirements"]}
    rows = []
    for requirement in plan["requirements"]:
        selection = requirement["selection"]
        if selection.get("counts_toward_cart_and_totals") is False:
            continue
        product, = selection["products"]
        identifier = requirement["requirement_id"]
        chosen = next(row for row in observed[identifier]["products"] if row["product_id"] == selected[identifier])
        option, = chosen["purchase_options"]
        quantity = product["quantity"]
        merchandise = product["merchandise_ore"]
        unit_price = option.get("merchandise_ore")
        practical = isinstance(choices[identifier], dict) and selection.get("coverage_status") == "practical_estimate"
        if practical and selection.get("coverage") is not None:
            raise ValueError(f"{requirement['item']} has measurable package coverage; select its product ID for an exact count")
        if (not practical and (selection.get("coverage_status", "exact") != "exact" or not selection.get("coverage"))
                or not chosen.get("package") or chosen["package"].get("quantity_kind") in {"minimum", "expected"}
                or option["price_kind"] != "exact" or type(unit_price) is not int
                or type(merchandise) is not int or merchandise != quantity * unit_price):
            raise ValueError(f"{requirement['item']} requires a fixed-size Oda package and an observed regular price")
        portion = {"ingredient": requirement["item"], "required": requirement["quantity"], "unit": requirement["unit"]}
        if allocation := selection.get("shared_package_allocation"):
            members = [requirements[ref] for ref in allocation["requirement_ids"]]
            # A shared SKU is only evidence for this exact food and physical measure.
            # Search aliases can also retrieve substitutes, so use the original food identities.
            foods = {produce_query(member["identity"]) for member in members}
            observations = [{k: v for k, v in candidate.items() if k != "observed_at"}
                            for ref in allocation["requirement_ids"] for candidate in observed[ref]["products"]
                            if candidate["product_id"] == selected[ref]]
            if (allocation["source"] != "internal_shared_allocation" or len(foods) != 1
                    or len(observations) != len(members) or any(obs != observations[0] for obs in observations[1:])):
                raise ValueError("shared Oda packages require the same measured food, unit and identical observed product")
            portion = {"ingredient": foods.pop(), "required": allocation["combined_required"], "unit": allocation["unit"],
                       "shared_requirements": [{"requirement_id": member["requirement_id"], "ingredient": member["item"],
                                                "required": member["quantity"], "unit": member["unit"],
                                                "sources": member["sources"]} for member in members]}
        rows.append({"requirement_id": identifier, **portion,
                     "coverage": selection["coverage"], "product_id": product["product_ref"],
                     **({"coverage_status": "practical_estimate", "quantity_basis": selection["quantity_basis"],
                         "package_description": chosen["display"]["package"],
                         "details_sha256": hosted_oda.arguments_digest({"description": chosen["display"]["package"],
                                                                      "price": chosen["display"]["price"]})}
                        if practical else {}),
                     "name": product["name"], "package": chosen["package"],
                     "package_count": quantity, "package_price_ore": unit_price, "merchandise_ore": merchandise,
                     "dietary_conditions": dict(Counter(item["condition"]
                                                        for item in product.get("dietary_assessments", [])))})
    package_count = sum(row["package_count"] for row in rows)
    if not 1 <= package_count <= MAX_PACKAGES:
        raise ValueError("The reviewed Oda package count exceeds the weekly shopping limit")
    return {"currency": "NOK", "items": rows, "package_count": package_count,
            "merchandise_ore": sum(row["merchandise_ore"] for row in rows),
            "unanswered_stock_rows": len(context["unanswered_stock"]), "unanswered_stock": context["unanswered_stock"]}


def ore(value, *, signed=False):
    return int(Decimal(hosted_oda.money(value, signed=signed)) * 100)


def cart_amounts(cart):
    return {key: ore(cart["totalBreakdown"][key], signed=key in {"productDiscounts", "couponDiscount"})
            for key in sorted(hosted_oda.BREAKDOWN_FIELDS)}


def cart_snapshot(cart, *, combine_groups=False, baseline=None):
    lines = {}
    for group in cart["groups"]:
        for line in group["items"]:
            product = line["product"]
            identity = str(product["id"])
            details = {key: product.get(key) for key in ("description", "price")}
            unit_price = _oda_ore(details["price"])
            if combine_groups and details["price"] is not None:
                details["price"] = ore(details["price"])
            entry = {"name": product["name"], "quantity": int(line["quantity"]),
                     "package": parse_package(product.get("description"), provider="oda"),
                     "package_price_ore": unit_price,
                     "details_sha256": hosted_oda.arguments_digest(details),
                     "amount_ore": ore(line["totalGrossAmount"])}
            # An older receipt may have captured the identical label and price before
            # its capacity was understood. Preserve its reviewed baseline representation.
            prior = baseline["lines"].get(identity) if baseline else None
            if prior and prior["package"] is None and prior["details_sha256"] == entry["details_sha256"]:
                entry["package"] = None
            if identity in lines:
                previous = lines[identity]
                if not combine_groups or any(previous[k] != entry[k] for k in ("name", "details_sha256")):
                    raise ValueError("the cart contains inconsistent observations of the same Oda product")
                entry["quantity"] += previous["quantity"]
                entry["amount_ore"] += previous["amount_ore"]
            lines[identity] = entry
    return {"lines": lines, "amounts_ore": cart_amounts(cart)}


def quoted_cart_lines(quote, baseline):
    lines = dict(baseline["lines"]) if baseline else {}
    for row in quote["items"]:
        identity = str(row["product_id"])
        original = lines.get(identity, {})
        quantity = max(row["package_count"], original.get("quantity", 0))
        price = row["package_price_ore"]
        lines[identity] = {**original, "name": row["name"], "quantity": quantity, "package": row["package"],
                           "package_price_ore": price, "amount_ore": quantity * price}
        if "details_sha256" in row:
            lines[identity]["details_sha256"] = row["details_sha256"]
    return lines


def quote_with_baseline(quote, baseline, *, comparison=False):
    existing = baseline["lines"]
    reviewed = quoted_cart_lines(quote, baseline)
    additions = []
    for row in quote["items"]:
        identity = str(row["product_id"])
        count = existing.get(identity, {}).get("quantity", 0)
        if count:
            if comparison:
                # The exact SKU and package establish coverage. A cart line can
                # carry an older price, a discount or no optional unit price.
                if existing[identity]["package"] != row["package"]:
                    raise ValueError("an existing menu product's package differs from Oda search")
            else:
                expected = {**reviewed[identity], "quantity": count, "amount_ore": count * row["package_price_ore"]}
                if any(existing[identity][key] != value for key, value in expected.items()):
                    raise ValueError("an existing menu product's package or price differs from Oda search")
        additional = reviewed[identity]["quantity"] - count
        additions.append({**row, "existing_package_count": count, "additional_package_count": additional,
                          "additional_merchandise_ore": additional * row["package_price_ore"]})
    return {**quote, "items": additions,
            "existing_items": [{"product_id": int(identity), "name": line["name"], "quantity": line["quantity"],
                                "merchandise_ore": line["amount_ore"]} for identity, line in sorted(existing.items())],
            "existing_cart_amounts_ore": baseline["amounts_ore"],
            "additional_package_count": sum(row["additional_package_count"] for row in additions),
            "additional_merchandise_ore": sum(row["additional_merchandise_ore"] for row in additions),
            "resulting_merchandise_ore": (baseline["amounts_ore"]["subtotal"] +
                                          sum(row["additional_merchandise_ore"] for row in additions))}


def cart_prices(cart, quote, baseline=None, descriptions=None):
    snapshot = cart_snapshot(cart, baseline=baseline)
    expected, actual = quoted_cart_lines(quote, baseline), snapshot["lines"]
    products = {str(line["product"]["id"]): line["product"]
                for group in cart["groups"] for line in group["items"]}
    observed_amounts = {key: row["amount_ore"] for key, row in actual.items()}
    quoted_amounts = {key: row["amount_ore"] for key, row in expected.items()}
    breakdown = snapshot["amounts_ore"]
    line_fields = {"quantity", "amount_ore"}
    product_details_match = (actual.keys() == expected.keys()
                             and all(all(actual[identity][key] == row[key] for key in row.keys() - line_fields)
                                     for identity, row in expected.items()))
    quantities_match = ({key: row["quantity"] for key, row in actual.items()}
                        == {key: row["quantity"] for key, row in expected.items()})
    identity_matches = quantities_match and all(
        price_independent_identity(products[key], actual[key], row, (descriptions or {}).get(key))
        for key, row in expected.items())
    line_sum = sum(observed_amounts.values())
    subtotal = breakdown["subtotal"]
    net_goods = subtotal + breakdown["productDiscounts"]
    basis = ("subtotal" if line_sum == subtotal else
             "subtotal_after_product_discounts" if line_sum == net_goods else None)
    # The displayed unit and extended line prices can straddle a product promotion.
    # Every discrepancy must fit within the retailer's itemized product discounts.
    unit_differences = sum(abs(row["package_price_ore"] * row["quantity"] - row["amount_ore"])
                           for row in actual.values() if row["package_price_ore"] is not None)
    prices_explained = (basis is not None and unit_differences <= -breakdown["productDiscounts"]
                        and all(product.get("price") is None or actual[key]["package_price_ore"] is not None
                                for key, product in products.items()))
    discount_matches = (identity_matches and product_details_match and prices_explained and line_sum == net_goods
                        and breakdown["productDiscounts"] < 0
                        and (observed_amounts == quoted_amounts
                             or sum(quoted_amounts.values()) == subtotal
                             and all(observed_amounts[key] <= price for key, price in quoted_amounts.items())))
    return {"currency": "NOK", "line_amounts_ore": observed_amounts, "breakdown_ore": breakdown,
            "product_details_match": product_details_match, "quantities_match": quantities_match,
            "product_identity_match": identity_matches, "line_amount_basis": basis,
            "price_review_eligible": identity_matches and prices_explained,
            "cart_sha256": hosted_oda.arguments_digest(snapshot),
            "matches_itemized_discount": discount_matches,
            "matches_review": (product_details_match and identity_matches and observed_amounts == quoted_amounts
                               and subtotal == sum(quoted_amounts.values()))}


def package_description_digest(description):
    text = _display_text(description, maximum=300)
    segments = text.split(", ") if text else []
    if (len(segments) >= 3 and segments[-2].casefold() == "boil-in-bag"
            and _oda_boil_in_bag_multipack(segments)):
        # The app presents the same verified multipack in two descriptor orders.
        # Keep the precise count, unit, total and any leading purchase limit.
        segments[-3:-1] = [segments[-2] + " " + segments[-3]]
        text = ", ".join(segments)
    return hosted_oda.arguments_digest(text)


def package_label_for_review(description):
    text = _display_text(description, maximum=300)
    return text if text and text.isprintable() else None


def price_independent_identity(product, actual, expected, description_digest):
    if actual["name"] != expected["name"]:
        return False
    description = product.get("description")
    if description_digest:
        catalog_label = _display_text(description, maximum=300)
        if description_digest not in {hosted_oda.arguments_digest(catalog_label), package_description_digest(catalog_label)}:
            return False
    # Baseline and estimated packages bind the literal description and original price
    # together. Reconstruct that price to verify the same description after repricing.
    details = expected.get("details_sha256")
    if details and actual["details_sha256"] != details:
        price = expected["package_price_ore"]
        original = None if price is None else f"{price // 100}.{price % 100:02}"
        if hosted_oda.arguments_digest({"description": description, "price": original}) != details:
            return False
    return actual["package"] == expected["package"] or expected["package"] is None and bool(details)

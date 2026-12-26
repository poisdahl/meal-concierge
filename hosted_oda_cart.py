"""Guarded cart changes through the attached Oda MCP."""
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import uuid

import oda_responses
import hosted_oda
import hosted_oda_delivery
import hosted_oda_menu
import hosted_oda_move
import hosted_oda_reduction
from install import bounded_json, write_json
from on_demand import _sync_directory
from runtime_ownership import file_lock


REGISTRY_NAME = ".meal-concierge-oda-carts"
ANCHOR_NAME = REGISTRY_NAME + "-identity.json"
DOT_WORKSPACE = Path("/workspace/shared")
BINDING_NAME = "hosted-oda-cart-binding.json"
LIBRARY_BINDING = "hosted-oda-library-binding.json"
GENERATION_NAME = "hosted-oda-cart-generation.json"
ORDER_CHANGES = {"reduction": hosted_oda_reduction, "move": hosted_oda_move}
FINISHED = ({"restored", "aborted", "reconciled_empty", "reconciled_baseline", "applied", "unchanged"}
            | hosted_oda_delivery.FINISHED | hosted_oda_reduction.FINISHED | hosted_oda_move.FINISHED)
BEFORE_WRITE = ({"reading_baseline", "baseline_verified", "checking_add", "menu_search", "menu_choices", "menu_review"}
                | hosted_oda_delivery.BEFORE_WRITE | hosted_oda_reduction.BEFORE_WRITE | hosted_oda_move.BEFORE_WRITE)
READBACK = {"verify_add", "verify_remove"}
WRITE_PHASES = {"awaiting_add_response": 1, "awaiting_remove_response": -1}
UNVERIFIED = {"add_response_unverified", "remove_response_unverified"}
NEEDS_RECOVERY = UNVERIFIED | WRITE_PHASES.keys()
READ_TOOLS = ("get_delivery_addresses", "get_cart")
STATUSES = (BEFORE_WRITE | READBACK | NEEDS_RECOVERY | FINISHED | {"added", "checking_remove"}
            | hosted_oda_delivery.PENDING | hosted_oda_reduction.PENDING | hosted_oda_move.PENDING)
# A weekly shortlist can contain five observations for every measured item.
JOURNAL_LIMIT = 2 * 1024 * 1024
JOURNAL_ENDING_RESERVE = 64 * 1024
LEGACY_JOURNAL_LIMIT = 512 * 1024
WEEKLY_MENU_JOURNAL_VERSION = 1
SELECTED_MENU_JOURNAL_VERSION = 1
SHARED_MENU_JOURNAL_VERSION = 1
BASELINE_JOURNAL_VERSION = 1
EMPTY_KEEP_JOURNAL_VERSION = 1
REDUCTION_READBACK_JOURNAL_VERSION = 1
REDUCTION_READBACK_ACTIONS = {"recheck_order_reduction", "retry_read", "observe_order_reduction",
                              "review_order_reduction_archive", "archive_order_reduction_unknown"}
MENU_MODES = {"keep": "keep", "restore": "restore", "keep_empty": "keep", "keep_existing": "keep",
              "restore_existing": "restore", "restore_from_receipt": "restore", "compare": "compare"}
# Earlier readers whitelist journal modes, including when opening an archived receipt.
MENU_MODES.update({f"selected_{mode}": public for mode, public in MENU_MODES.items()})


def require_fields(value, fields):
    if not isinstance(value, dict) or value.keys() != set(fields):
        raise ValueError("unexpected fields for the hosted Oda cart action")


def provider_id(value):
    return type(value) is int and 0 < value <= 2**53 - 1


def selected_row_ids(ids):
    if (not isinstance(ids, list) or not 1 <= len(ids) <= hosted_oda_menu.MAX_REQUIREMENTS
            or any(not isinstance(ref, str) or not re.fullmatch(r"req:[0-9a-f]{24}", ref) for ref in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("selected_requirement_ids must be a nonempty list of distinct measured ingredient IDs")
    return sorted(ids)


def private_path(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("hosted Oda cart records must be private and owned by the installer user")


def read_private(path, maximum=16384):
    private_path(path, stat.S_ISREG)
    return bounded_json(path, maximum)


def in_dot_workspace(state):
    return (state.is_relative_to(DOT_WORKSPACE) and DOT_WORKSPACE.is_dir()
            and DOT_WORKSPACE.resolve(strict=True) == DOT_WORKSPACE)


def workspace_registry(state):
    if os.path.lexists(state / LIBRARY_BINDING):
        raise ValueError("use this household's original Library cart register")
    if not in_dot_workspace(state):
        raise ValueError("hosted Oda cart writes require a household in the retained Dot workspace")
    return DOT_WORKSPACE / REGISTRY_NAME


def order_change(record):
    return next((protocol for field, protocol in ORDER_CHANGES.items() if field in record), None)


def verify_record(record):
    if record is None:
        return
    identity = record.get("operation_id") if isinstance(record, dict) else None
    try:
        valid = isinstance(identity, str) and str(uuid.UUID(identity)) == identity
    except ValueError:
        valid = False
    if (not valid or not isinstance(record.get("status"), str) or record["status"] not in STATUSES
            or not isinstance(record.get("owner"), str) or not isinstance(record.get("plugin_id"), str)
            or not isinstance(record.get("build"), dict)
            or "source_commit" not in record["build"] or not isinstance(record.get("account"), str)):
        raise ValueError("the original hosted Oda cart journal is invalid")
    protocol = order_change(record)
    if protocol:
        protocol.validate(record)
    elif "delivery" in record:
        delivery = record["delivery"]
        if (not isinstance(delivery, dict) or not provider_id(delivery.get("address_id"))
                or not provider_id(delivery.get("slot_id")) or not isinstance(delivery.get("slot_ref"), str)
                or record["status"] not in hosted_oda_delivery.FINISHED | hosted_oda_delivery.BEFORE_WRITE
                | hosted_oda_delivery.PENDING | {"aborted"} or "menu" in record or "product_id" in record):
            raise ValueError("the original hosted Oda delivery journal is invalid")
    elif "menu" not in record and not provider_id(record.get("product_id")):
        raise ValueError("the original hosted Oda cart product is invalid")
    if "menu" in record:
        menu = record["menu"]
        if (not isinstance(menu, dict) or not isinstance(menu.get("mode"), str)
                or menu["mode"] not in MENU_MODES or not isinstance(menu.get("source"), dict)):
            raise ValueError("the original hosted Oda menu journal is invalid")
        scoped = menu["mode"].startswith("selected_")
        ids = menu.get("selected_requirement_ids")
        if (scoped != ("selected_requirement_ids" in menu)
                or scoped and selected_row_ids(ids) != ids):
            raise ValueError("the original hosted Oda menu ingredient selection is invalid")
        if MENU_MODES[menu["mode"]] == "compare" and record["status"] not in {"menu_search", "menu_choices", "unchanged", "aborted"}:
            raise ValueError("a read-only menu comparison cannot authorize an Oda cart change")


@contextmanager
def registry(state, directory, *, initialize, allow_unbound=False):
    binding_file = state / BINDING_NAME
    binding = read_private(binding_file) if os.path.lexists(binding_file) else None
    if (not directory.is_absolute() or directory.name != REGISTRY_NAME
            or directory.resolve(strict=False) != directory or not directory.parent.is_dir()):
        raise ValueError("use the canonical private hosted Oda cart registry in the retained workspace")
    if binding is not None:
        require_fields(binding, ("registry", "key"))
        if binding["registry"] != str(directory):
            raise ValueError("use the original hosted Oda cart registry")
    elif not initialize and not allow_unbound:
        raise ValueError("this household has no hosted Oda cart registry binding")

    anchor = directory.parent / ANCHOR_NAME
    with file_lock(directory.parent / (REGISTRY_NAME + ".lock")):
        ledger = directory / "ledger.json"
        if not os.path.lexists(anchor) and not os.path.lexists(directory) and binding is None and initialize:
            key = uuid.uuid4().hex
            write_json(anchor, {"key": key, "write_generation": 0})
            directory.mkdir(mode=0o700)
            _sync_directory(directory.parent)
            write_json(ledger, {"key": key, "write_generation": 0, "current": None})
        anchor_value = read_private(anchor)
        require_fields(anchor_value, ("key", "write_generation"))
        private_path(directory, stat.S_ISDIR)
        saved = read_private(ledger, JOURNAL_LIMIT)
        fields = ("key", "write_generation", "current")
        versioned = "checkout_recovery_version" in saved
        require_fields(saved, fields + ("checkout_recovery_version",) if versioned else fields)
        verify_record(saved["current"])
        checkout = hosted_oda_delivery.checkout
        recovery_version = saved.get("checkout_recovery_version")
        if versioned and (type(recovery_version) is not int
                          or recovery_version not in checkout.READABLE_JOURNAL_VERSIONS
                          or (saved["current"] or {}).get("status") not in checkout.PENDING):
            raise ValueError("use a release that can preserve the original Oda checkout journal version")
        key = saved["key"]
        if (key != anchor_value["key"] or not isinstance(key, str) or len(key) != 32
                or any(char not in "0123456789abcdef" for char in key)):
            raise ValueError("the original hosted Oda cart registry is invalid")
        generation = saved["write_generation"]
        if (type(generation) is not int or generation < 0 or type(anchor_value["write_generation"]) is not int
                or generation != anchor_value["write_generation"]):
            raise ValueError("the hosted Oda cart ledger and workspace write generation disagree")
        expected = {"registry": str(directory), "key": key}
        witness_file = state / GENERATION_NAME
        if os.path.lexists(witness_file):
            witness = read_private(witness_file)
            require_fields(witness, ("key", "write_generation"))
            if (witness["key"] != key or type(witness["write_generation"]) is not int
                    or not 0 <= witness["write_generation"] <= generation):
                raise ValueError("the hosted Oda cart registry predates this household's last write")
        if binding is None and initialize:
            write_json(binding_file, expected)
        elif binding is not None and binding != expected:
            raise ValueError("the original hosted Oda cart registry binding changed")
        yield anchor, ledger, saved


def journal_declarations(target, filename):
    module = target / filename
    if not module.is_file():
        return ()
    with module.open("rb") as stream:
        return stream.read(8192).splitlines()


def supports_menu_journal(target, mode):
    lines = journal_declarations(target, "hosted_oda_cart.py")
    return (f"BASELINE_JOURNAL_VERSION = {BASELINE_JOURNAL_VERSION}".encode() in lines
            and (mode != "keep_empty" or f"EMPTY_KEEP_JOURNAL_VERSION = {EMPTY_KEEP_JOURNAL_VERSION}".encode() in lines))


def supports_checkout_journal(target):
    version = hosted_oda_delivery.checkout.CHECKOUT_RECOVERY_JOURNAL_VERSION
    return f"CHECKOUT_RECOVERY_JOURNAL_VERSION = {version}".encode() in journal_declarations(target, "hosted_oda_checkout.py")


def require_idle(state, *, target_program=None, check_target_later=False, activate_checkout=False):
    """Keep the issuing program selectable until its original cart is settled."""
    if os.path.lexists(state / LIBRARY_BINDING):
        binding = read_private(state / LIBRARY_BINDING)
        if binding.get("retired") is True:
            return
        import hosted_oda_library_cart as shopping
        if binding.get("format") == shopping.FORMAT:
            if check_target_later and target_program is None:
                return
            if target_program is not None:
                from install import candidate_identity
                if (binding.get("version", 0) > 0 and os.path.lexists(state / GENERATION_NAME)
                        and read_private(state / GENERATION_NAME) == shopping.ownership_marker(binding)
                        and binding["program"] == shopping.program_identity(candidate_identity(target_program))):
                    return
            raise ValueError("settle any open Oda operation and run the register upgrade returned by "
                             "prepare-program before applying that prepared update")
        raise ValueError("settle the cart and retire the original Library register before changing its program")
    bound = os.path.lexists(state / BINDING_NAME) or os.path.lexists(state / GENERATION_NAME)
    if not bound and not state.is_relative_to(DOT_WORKSPACE):
        return
    directory = workspace_registry(state)
    if not (bound or os.path.lexists(directory) or os.path.lexists(directory.parent / ANCHOR_NAME)):
        return
    with registry(state, directory, initialize=False, allow_unbound=True) as (_, ledger, saved):
        current = saved["current"]
        if not current or current["owner"] != str(state):
            return
        if current["status"] not in FINISHED:
            if "reduction" in current:
                target = current["reduction"]
                if current["status"] != "reduction_readback":
                    raise ValueError("recheck the original hosted Oda order reduction before changing its program")
                if now() < hosted_oda.response_time(target.get("dispatch_expires_at")):
                    raise ValueError("wait for the original Oda reduction permit to expire before changing its program")
                if "frame" in current and current["frame"]["native_browser"]["action"] != "read_order_reduction_receipt":
                    raise ValueError("the original Oda reduction still holds a non-readback frame")
                if check_target_later and target_program is None:
                    return
                marker = f"REDUCTION_READBACK_JOURNAL_VERSION = {REDUCTION_READBACK_JOURNAL_VERSION}".encode()
                if target_program is None or marker not in journal_declarations(target_program, "hosted_oda_cart.py"):
                    raise ValueError("retain the original Oda reduction in a reduction-readback compatible release")
                if activate_checkout:
                    # Publication retires reads and previews from the previous program.
                    # Preserve the original one-click permit's expiry and every approved fact.
                    current.pop("frame", None)
                    target.pop("archive_review", None)
                    current["reduction_readback_build"] = None
                    write_record(ledger, {"key": saved["key"], "write_generation": saved["write_generation"]}, current,
                                 recovery_version=saved.get("checkout_recovery_version"))
                return
            checkout = hosted_oda_delivery.checkout
            if current["status"] in checkout.PENDING:
                delivery = current["delivery"]
                if now() < checkout.retire_after(delivery["checkout"], owner_handoff=delivery.get("owner_handoff", False)):
                    raise ValueError("wait for the original Oda checkout permit to expire before changing its program")
                if check_target_later and target_program is None:
                    return
                if target_program is None or not supports_checkout_journal(target_program):
                    raise ValueError("retain the original pending Oda checkout in a checkout-recovery compatible release")
                previous_version = saved.get("checkout_recovery_version")
                recovery_version = checkout.CHECKOUT_RECOVERY_JOURNAL_VERSION if activate_checkout else previous_version
                if (current.get("checkout_recovery_deferred") is not True or "maintenance_deferred" in current
                        or "vipps_retry" in current.get("frame", {}) or recovery_version != previous_version):
                    # Before publication the issuing build must still read the pending journal.
                    if activate_checkout:
                        checkout.migrate_retirement(delivery["checkout"], previous_version)
                    checkout.defer_recovery(current)
                    write_record(ledger, {"key": saved["key"], "write_generation": saved["write_generation"]}, current,
                                 recovery_version=recovery_version)
                return
            if current.get("maintenance_deferred") is not True:
                raise ValueError("finish the original hosted Oda cart or checkout operation before changing its program")
            if target_program is not None and "menu" in current:
                if not (target_program / "hosted_oda_menu.py").is_file():
                    raise ValueError("the target program cannot read the deferred Oda menu operation; retain a menu-capable release")
                mode = current["menu"]["mode"].removeprefix("selected_")
                if "selected_requirement_ids" in current["menu"]:
                    marker = f"SELECTED_MENU_JOURNAL_VERSION = {SELECTED_MENU_JOURNAL_VERSION}".encode()
                    if marker not in journal_declarations(target_program, "hosted_oda_cart.py"):
                        raise ValueError("retain a program that supports the selected Oda shopping-list ingredients")
                if any("shared_requirements" in row for row in current["menu"].get("quote", {}).get("items", [])):
                    marker = f"SHARED_MENU_JOURNAL_VERSION = {SHARED_MENU_JOURNAL_VERSION}".encode()
                    if marker not in journal_declarations(target_program, "hosted_oda_cart.py"):
                        raise ValueError("retain a program that can recover the original shared Oda package quantities")
                if current["menu"].get("weekly_review"):
                    marker = f"WEEKLY_MENU_JOURNAL_VERSION = {WEEKLY_MENU_JOURNAL_VERSION}".encode()
                    if marker not in journal_declarations(target_program, "hosted_oda_cart.py"):
                        raise ValueError("retain a program that can recover this weekly Oda review")
                if mode not in {"keep", "restore"} and not supports_menu_journal(target_program, mode):
                    raise ValueError("the target program cannot preserve the original Oda cart baseline or undo receipt")
        elif "menu" in current or "delivery" in current or order_change(current):
            archive_record(directory, current)
            write_json(ledger, {**saved, "current": None})


def require_no_pending_write(state):
    directory = workspace_registry(state)
    if not (os.path.lexists(directory) or os.path.lexists(directory.parent / ANCHOR_NAME)
            or os.path.lexists(state / BINDING_NAME)):
        return
    with registry(state, directory, initialize=False, allow_unbound=True) as (_, _, saved):
        if (saved["current"] or {}).get("status") in STATUSES - FINISHED:
            raise ValueError("reconcile the original Oda cart, delivery or checkout operation before handing off an order change")


def now():
    return datetime.now(timezone.utc)


def baseline_quantities(record):
    baseline = record.get("menu", {}).get("baseline_cart")
    return {key: line["quantity"] for key, line in baseline["lines"].items()} if baseline else {}


def added_quantities(record):
    if "menu" not in record:
        return {str(record["product_id"]): 1}
    menu = record["menu"]
    if "partial_add_quantities" in menu:
        return menu["partial_add_quantities"]
    return {str(row["product_id"]): quantity for row in menu["quote"]["items"]
            if (quantity := row.get("additional_package_count", row["package_count"])) > 0}


def target_quantities(record):
    target = baseline_quantities(record)
    for identity, quantity in added_quantities(record).items():
        target[identity] = target.get(identity, 0) + quantity
    return target


def mutation_arguments(record, sign):
    return {"operations": [{"productId": int(product_id), "quantity": sign * quantity}
                           for product_id, quantity in added_quantities(record).items()]}


def frame(record, *, observed=None):
    started = now()
    expires = started + timedelta(minutes=5) if observed is None else observed + timedelta(minutes=2)
    if expires <= started:
        raise ValueError("the Oda pre-dispatch observation expired")
    value = {"frame_id": uuid.uuid4().hex, "plugin_id": record["plugin_id"],
             "issued_at": started.isoformat(), "expires_at": expires.isoformat()}
    if observed is not None:
        sign = WRITE_PHASES[record["status"]]
        return {**value, "tool": "manipulate_cart", "arguments": mutation_arguments(record, sign)}
    tools = [{"tool": name, "arguments": {}} for name in READ_TOOLS]
    if "menu" in record and record["status"] in {"menu_search", "checking_add"}:
        batches = hosted_oda_menu.search_batches(record["menu"]["search_arguments"])
        tools[1:1] = [{"tool": "product_search", "arguments": arguments} for arguments in batches]
        if record["status"] == "menu_search" and record["menu"].get("preserve_existing") is not True:
            tools.pop()
    return {**value, "tools": tools}


def match_frame(saved, value):
    if value["frame_id"] != saved["frame_id"] or value["plugin_id"] != saved["plugin_id"]:
        raise ValueError("the observation belongs to a different hosted Oda frame or plugin")


def address_selection(addresses):
    if not isinstance(addresses, list) or not 1 <= len(addresses) <= 100:
        raise ValueError("Oda cart writes require a stable selected-address observation")
    identifiers, selections = set(), []
    for item in hosted_oda.provider_fields(addresses, reject_purchase_markers=True):
        require_fields(item, ("id", "isSelected"))
        identity, selected = item["id"], item["isSelected"]
        if not provider_id(identity) or type(selected) is not bool or identity in identifiers:
            raise ValueError("the Oda address identity observation is invalid")
        identifiers.add(identity)
        if selected:
            selections.append(identity)
    if len(selections) != 1:
        raise ValueError("Oda cart writes require exactly one selected delivery address")
    return {"ids": sorted(identifiers), "selected": selections[0]}


def account_fingerprint(addresses, key):
    payload = hosted_oda.arguments_digest(address_selection(addresses))
    return hmac.new(bytes.fromhex(key), payload.encode(), hashlib.sha256).hexdigest()


def provider_observations(value):
    # The frame, arguments, browser evidence and local is_error have distinct
    # contracts. Keep product pages raw until the search validator sees them.
    keys = {"cart", "slots", "existing_orders", "order", "tracking"}
    return {key: hosted_oda.provider_fields(item) if key in keys else item for key, item in value.items()}


def cart_response_digest(cart):
    """Bind the original cart spelling and amounts, excluding purchase history."""
    return hosted_oda.arguments_digest(oda_responses.without_purchase_markers(cart))


def validate_cart(cart):
    if not isinstance(cart, dict) or cart.keys() != hosted_oda.CART_FIELDS | {"deliverySlot"}:
        raise ValueError("the original unreserved Oda test cart could not be verified")
    hosted_oda.cart_view({key: cart[key] for key in hosted_oda.CART_FIELDS})


def cart_quantities(cart, *, one_group=False):
    groups = cart["groups"]
    if (cart["deliverySlot"] is not None or (one_group and len(groups) > 1)
            or any(group.keys() != {"items"} for group in groups)):
        return None
    quantities = {}
    for group in groups:
        for item in group["items"]:
            product = str(item["product"]["id"])
            quantity = item["quantity"]
            if (product in quantities or type(quantity) not in (int, float)
                    or quantity <= 0 or quantity % 1):
                return None
            quantities[product] = int(quantity)
    return quantities if cart["productQuantityCount"] == sum(quantities.values()) else None


def cart_matches(cart, record, filled):
    expected = target_quantities(record) if filled else baseline_quantities(record)
    return cart_quantities(cart, one_group="menu" not in record) == expected


def bound_times(record, pending, value, key, time_field, *, check_account=True):
    match_frame(pending, value)
    address_time = hosted_oda.response_time(value["address_observed_at"])
    observation_time = hosted_oda.response_time(value[time_field])
    if not (hosted_oda.response_time(pending["issued_at"]) <= address_time <= observation_time
            <= now() < hosted_oda.response_time(pending["expires_at"])):
        raise ValueError("the original hosted Oda observation times or read frame changed")
    account = account_fingerprint(value["addresses"], key)
    if check_account and not hmac.compare_digest(record["account"], account):
        raise ValueError("the selected Oda account/address context changed")
    return address_time, observation_time


def bound_observation(record, pending, value, key, *, catalog=False):
    fields = ("action", "frame_id", "plugin_id", "address_observed_at", "cart_observed_at", "addresses", "cart")
    require_fields(value, fields + ("products_observed_at", "catalog_arguments", "catalog") if catalog else fields)
    address_time, cart_time = bound_times(record, pending, value, key, "cart_observed_at")
    validate_cart(value["cart"])
    return address_time, cart_time


def approved_menu_source(record, locks):
    menu = record["menu"]
    source = menu["source"]
    return locks.enter_context(hosted_oda_menu.source(source["home"], DOT_WORKSPACE,
                                                      menu.get("selected_requirement_ids"), expected_binding=source))


def menu_search_views(menu, value, address_time, observed):
    batches = hosted_oda_menu.search_batches(menu["search_arguments"])
    expected = batches[0] if len(batches) == 1 else batches
    if hosted_oda.arguments_digest(expected) != hosted_oda.arguments_digest(value["catalog_arguments"]):
        raise ValueError("arguments do not match the original hosted Oda product search")
    if len(batches) == 1:
        return hosted_oda.product_search_views(value["catalog"], expected, observed.isoformat())
    replies = value["catalog"]
    if not isinstance(replies, list) or len(replies) != len(batches):
        raise ValueError("supply every emitted Oda search reply in order")
    views = {}
    previous = address_time
    for arguments, reply in zip(batches, replies):
        require_fields(reply, ("observed_at", "response"))
        timestamp = hosted_oda.response_time(reply["observed_at"])
        if not previous <= timestamp <= observed:
            raise ValueError("an Oda product search is outside the current read frame")
        views.update(hosted_oda.product_search_views(reply["response"], arguments, timestamp.isoformat()))
        previous = timestamp
    if previous != observed:
        raise ValueError("use the final Oda search reply's observation time")
    return views


def menu_review(context, menu, views, choices):
    review = hosted_oda_menu.quote(context, views, choices)
    if "selected_requirement_ids" in menu:
        review.update(shopping_scope="selected_ingredients", selected_requirement_ids=menu["selected_requirement_ids"],
                      selection_summary=context["selection_summary"])
    if "baseline_cart" in menu:
        review = hosted_oda_menu.quote_with_baseline(review, menu["baseline_cart"], comparison=MENU_MODES[menu["mode"]] == "compare")
    return review


def menu_review_digest(record, menu, review):
    return hosted_oda.arguments_digest({
        "source": menu["source"], "quote": review, "mode": menu["mode"], "plugin_id": record["plugin_id"],
        "operation_id": record["operation_id"], "account": record["account"],
        **({"baseline": menu["baseline_cart"]} if "baseline_cart" in menu else {}),
    })


def observe_menu_search(record, value, key, locks):
    if record["status"] != "menu_search":
        raise ValueError("no original Oda menu search frame is awaiting a reply")
    menu = record["menu"]
    pending = record["frame"]
    if menu.get("preserve_existing") is True:
        address_time, cart_time = bound_observation(record, pending, value, key, catalog=True)
        observed = hosted_oda.response_time(value["products_observed_at"])
        if not address_time <= observed <= cart_time:
            raise ValueError("the Oda product search must occur between the account and cart reads")
        cart = value["cart"]
        comparing = MENU_MODES[menu["mode"]] == "compare"
        if comparing:
            menu["delivery_slot_selected"] = cart["deliverySlot"] is not None
        elif cart_quantities(cart) is None:
            raise ValueError("use an unreserved Oda cart within the supported size with unique ungrouped items")
        baseline = hosted_oda_menu.cart_snapshot(cart, combine_groups=comparing)
        if len(baseline["lines"]) > hosted_oda_menu.MAX_BASELINE_LINES:
            raise ValueError("too many distinct products in the Oda basket for a menu review")
        if not comparing and baseline["amounts_ore"]["subtotal"] != sum(line["amount_ore"] for line in baseline["lines"].values()):
            raise ValueError("the existing Oda cart line amounts do not match its merchandise subtotal")
        menu["baseline_cart"] = baseline
        if len(baseline["lines"]) > 32:  # Earlier builds cannot restore this baseline.
            menu["weekly_review"] = True
        menu["baseline_amounts_ore"] = baseline["amounts_ore"]
    else:
        require_fields(value, ("action", "frame_id", "plugin_id", "address_observed_at",
                               "products_observed_at", "addresses", "catalog_arguments", "catalog"))
        address_time, observed = bound_times(record, pending, value, key, "products_observed_at")
    context = approved_menu_source(record, locks)
    menu["observations"] = menu_search_views(menu, value, address_time, observed)
    menu["candidates"] = hosted_oda_menu.candidates(context, menu["observations"])
    menu["observed_at"] = observed.isoformat()
    record["status"] = "menu_choices"
    record.pop("frame")


def select_menu(record, choices, locks):
    if record["status"] not in {"menu_choices", "menu_review"}:
        raise ValueError("complete the official Oda menu search before choosing products")
    context = approved_menu_source(record, locks)
    menu = record["menu"]
    review = menu_review(context, menu, menu["observations"], choices)
    if MENU_MODES[menu["mode"]] == "compare":
        matched = {row["product_id"] for row in review["items"]}
        review["other_cart_items"] = [row for row in review["existing_items"] if row["product_id"] not in matched]
        review["cart_line_sum_ore"] = sum(row["merchandise_ore"] for row in review["existing_items"])
        review["resulting_merchandise_basis"] = "observed_cart_subtotal_plus_missing_packages_at_catalog_prices"
        menu["quote"] = review
        menu.pop("observations")
        menu.pop("candidates")
        record["status"] = "unchanged"
        return
    if review["package_count"] > 24 or any(isinstance(choice, dict) for choice in choices.values()):
        menu["weekly_review"] = True
    menu.update(choices=choices, quote=review, review_digest=menu_review_digest(record, menu, review))
    record["status"] = "menu_review"


def covered_menu_choices(quote):
    return {member["requirement_id"]: row["product_id"] for row in quote["items"]
            for member in row.get("shared_requirements", [row])}


def selected_package_descriptions(quote, candidates, *, digest=hosted_oda_menu.package_description_digest):
    selected = covered_menu_choices(quote)
    return {str(product["product_id"]): digest(product["display"]["package"])
            for row in candidates for product in row["products"]
            if product["product_id"] == selected[row["requirement_id"]]}


def verify_menu_prices(record, value, address_time, cart_time, locks):
    observed = hosted_oda.response_time(value["products_observed_at"])
    if not address_time <= observed <= cart_time:
        raise ValueError("the fresh Oda product search must occur between the account and cart reads")
    menu = record["menu"]
    context = approved_menu_source(record, locks)
    views = menu_search_views(menu, value, address_time, observed)
    fresh_quote = menu_review(context, menu, views, menu["choices"])
    if fresh_quote != menu["quote"]:
        original_prices = {row["product_id"]: row["package_price_ore"] for row in menu["quote"]["items"]}
        differences = []
        for row in fresh_quote["items"]:
            previous = original_prices.get(row["product_id"])
            current = row["package_price_ore"]
            if previous is not None and previous != current:
                differences.append(f"{row['name']}: {previous} → {current} øre per package")
                if len(differences) == 3:
                    break
        detail = " (" + ", ".join(differences) + ")" if differences else ""
        raise ValueError(f"Oda package or merchandise price changed{detail}; prepare and approve a new plan")
    if "package_descriptions" in menu:
        candidates = hosted_oda_menu.candidates(context, views)
        fresh = selected_package_descriptions(menu["quote"], candidates)
        if (fresh != menu["package_descriptions"]
                and selected_package_descriptions(menu["quote"], candidates, digest=hosted_oda.arguments_digest)
                    != menu["package_descriptions"]):
            raise ValueError("Oda selected package description changed; prepare and approve a new plan")


def observed_menu_prices(menu, cart):
    return hosted_oda_menu.cart_prices(cart, menu["quote"], menu.get("baseline_cart"), menu.get("package_descriptions"))


def verified_menu_prices(reply, readback):
    if reply["matches_review"] and readback["matches_review"]:
        return reply["breakdown_ore"] == readback["breakdown_ore"]
    return (reply.get("matches_itemized_discount") and readback["matches_itemized_discount"]
            and reply["cart_sha256"] == readback["cart_sha256"])


def can_review_cart_prices(record):
    menu = record.get("menu", {})
    return (record["status"] == "added" and MENU_MODES.get(menu.get("mode")) == "keep"
            and "restores_operation_id" not in record and "partial_add_quantities" not in menu
            and isinstance(record.get("add_response"), dict) and record["add_response"].get("is_error") is False
            and all(isinstance(menu.get(source), dict) and menu[source].get("quantities_match") is True
                    for source in ("add_reply_prices", "cart_review"))
            and menu["add_reply_prices"].get("product_identity_match") is not False)


def review_cart_prices(record, value, key):
    if (not can_review_cart_prices(record)
            or record["add_response"].get("arguments_sha256") != hosted_oda.arguments_digest(mutation_arguments(record, 1))):
        raise ValueError("only a verified, complete saved-menu keep addition can review changed Oda prices")
    action = value["action"]
    menu = record["menu"]
    if action == "review_cart_prices":
        record.pop("recovery_read", None)
        menu.pop("cart_price_review", None)
        record["price_read"] = frame(record)
        return
    review = menu.get("cart_price_review", {})
    if action == "approve_cart_prices":
        if (not review or review.get("approved") or review["review_digest"] != value["review_digest"]
                or type(value["approved_cart_total_ore"]) is not int
                or review["cart_payable_ore"] != value["approved_cart_total_ore"]):
            raise ValueError("approve the current Oda basket price review and its exact cart payable in øre")
        if now() >= hosted_oda.response_time(review["expires_at"]):
            raise ValueError("the Oda basket price review expired; run review_cart_prices again on the same operation")
        review["approved"] = True
        record["price_read"] = frame(record)
        return

    pending = record.get("price_read")
    if not pending:
        raise ValueError("request a fresh price read on the original Oda menu operation")
    # Older evidence was hashed with the original wire field names.
    original = value.get("cart")
    value = provider_observations(value)
    _, observed_at = bound_observation(record, pending, value, key)
    cart = value["cart"]
    if not cart_matches(cart, record, True):
        raise ValueError("the original unreserved Oda products and quantities changed")
    prices = observed_menu_prices(menu, cart)
    if not prices["price_review_eligible"]:
        raise ValueError("the reviewed Oda product identities, packages or itemized prices could not be verified")
    reply = menu["add_reply_prices"]
    # Older add receipts only bound the price and identity together. The hash
    # of their original successful response can still prove an identical cart.
    original_identity = reply.get("product_identity_match", reply.get("product_details_match")) is True
    if not original_identity:
        saved = record["add_response"].get("response_sha256")
        # Older receipts could also bind the exact unfiltered response.
        if "product_identity_match" in reply or saved not in (cart_response_digest(original),
                                                              hosted_oda.arguments_digest(original)):
            raise ValueError("the original Oda addition has insufficient matching product evidence for repricing")
    if review.get("approved"):
        if review["cart_sha256"] != prices["cart_sha256"]:
            raise ValueError("the Oda cart changed after price approval; review its current terms again")
        menu.update(applied_cart_sha256=prices["cart_sha256"], cart_review=prices, cart_url=cart["url"])
        record.pop("price_read")
        record["status"] = "applied"
        return

    snapshot = hosted_oda_menu.cart_snapshot(cart, baseline=menu.get("baseline_cart"))
    amounts = prices["breakdown_ore"]
    quoted = hosted_oda_menu.quoted_cart_lines(menu["quote"], menu.get("baseline_cart"))
    labels = {str(line["product"]["id"]): hosted_oda_menu.package_label_for_review(line["product"].get("description"))
              for group in cart["groups"] for line in group["items"]}
    rows = [{"product_id": int(identity), "name": row["name"], "package_description": labels[identity],
             "quantity": row["quantity"],
             "reviewed_package_price_ore": quoted[identity]["package_price_ore"],
             "reviewed_line_amount_ore": quoted[identity]["amount_ore"],
             "package_price_ore": row["package_price_ore"], "line_amount_ore": row["amount_ore"]}
            for identity, row in sorted(snapshot["lines"].items())]
    facts = {"currency": "NOK", "cart_sha256": prices["cart_sha256"], "products": rows,
             "line_amount_basis": prices["line_amount_basis"], "breakdown_ore": amounts,
             "cart_payable_ore": amounts["total"], "observed_at": observed_at.isoformat(),
             "expires_at": (observed_at + timedelta(minutes=10)).isoformat()}
    digest = hosted_oda.arguments_digest({"original_menu_review": menu["review_digest"], "frame_id": pending["frame_id"],
                                          "operation_id": record["operation_id"], "account": record["account"],
                                          "plugin_id": record["plugin_id"], "prices": facts})
    menu["cart_price_review"] = {**facts, "review_digest": digest, "approved": False}
    record.pop("price_read")


def observe(record, value, key, locks):
    status, pending = record["status"], record.get("frame")
    if status not in {"reading_baseline", "checking_add", "checking_remove", *READBACK} or pending is None:
        raise ValueError("no original read frame can accept this observation")
    reprice = status == "checking_add" and "menu" in record
    address_time, cart_time = bound_observation(record, pending, value, key, catalog=reprice)
    cart = value["cart"]
    if not cart_matches(cart, record, status in {"verify_add", "checking_remove"}):
        raise ValueError("the Oda cart has unexpected products, grouped lines or a selected slot")
    menu = record.get("menu")
    baseline = menu.get("baseline_cart") if menu else None
    if baseline and status in {"reading_baseline", "checking_add"} and hosted_oda_menu.cart_snapshot(cart, baseline=baseline) != baseline:
        raise ValueError("the existing Oda cart changed after review; prepare a new plan")
    if reprice:
        verify_menu_prices(record, value, address_time, cart_time, locks)
        if hosted_oda_menu.cart_amounts(cart) != menu["baseline_amounts_ore"]:
            raise ValueError("the Oda cart amounts changed before application; review a new plan")
    if status == "checking_remove" and "restores_operation_id" in record:
        if hosted_oda.arguments_digest(hosted_oda_menu.cart_snapshot(cart, baseline=baseline)) != menu["applied_cart_sha256"]:
            raise ValueError("the Oda cart changed since the applied menu receipt; no restoration was issued")
    nothing_to_add = reprice and not added_quantities(record)
    if menu and (status == "verify_add" or nothing_to_add):
        menu["cart_review"] = observed_menu_prices(menu, cart)
        menu["cart_url"] = cart["url"]
    record.pop("frame")
    record.pop("recovery_read", None)
    record.pop("recovery_observation", None)
    if nothing_to_add:
        record["status"] = "unchanged"
    elif status == "reading_baseline":
        if menu and baseline is None:
            menu["baseline_amounts_ore"] = hosted_oda_menu.cart_amounts(cart)
        record["status"] = "baseline_verified"
    elif status in {"checking_add", "checking_remove"}:
        record["status"] = "awaiting_add_response" if status == "checking_add" else "awaiting_remove_response"
        record["frame"] = frame(record, observed=address_time)
    elif status == "verify_add":
        keep = (menu and MENU_MODES[menu["mode"]] == "keep" and "partial_add_quantities" not in menu
                and verified_menu_prices(menu["add_reply_prices"], menu["cart_review"]))
        record["status"] = "applied" if keep else "added"
        if keep:
            menu["applied_cart_sha256"] = hosted_oda.arguments_digest(hosted_oda_menu.cart_snapshot(cart, baseline=baseline))
    else:
        record_restoration(record, cart)
        record["status"] = "restored"


def record_restoration(record, cart):
    if "menu" not in record:
        return
    menu = record["menu"]
    menu["restored_amounts_ore"] = hosted_oda_menu.cart_amounts(cart)
    if "baseline_cart" in menu:
        baseline = menu["baseline_cart"]
        menu["restored_lines_match"] = (hosted_oda_menu.cart_snapshot(cart, baseline=baseline)["lines"] == baseline["lines"]
                                        and menu.get("remove_reply_lines_match", True))


def observe_recovery(record, value, key):
    pending = record.get("recovery_read")
    if record["status"] not in NEEDS_RECOVERY | READBACK | {"added"} or pending is None:
        raise ValueError("request a read-only hosted Oda recovery observation first")
    _, cart_time = bound_observation(record, pending, value, key)
    cart = value["cart"]
    observation = "other_cart"
    baseline_matches = cart_matches(cart, record, False)
    if baseline_matches:
        observation = "baseline_unreserved" if baseline_quantities(record) else "empty_unreserved"
    elif cart_matches(cart, record, True):
        observation = "reviewed_products_unreserved" if "menu" in record else "single_test_unit_unreserved"
    record["recovery_observation"] = {"observed_at": cart_time.isoformat(), "cart": observation}
    record.pop("recovery_read")
    status = record["status"]
    # A linked undo carries the earlier add receipt. Only its own inverse
    # acknowledgement can settle it by observation.
    can_settle = (status == "verify_remove"
                  or (status in {"verify_add", "added"} and "restores_operation_id" not in record))
    if baseline_matches and can_settle:
        record["status"] = "restored" if status == "verify_remove" else (
            "reconciled_baseline" if baseline_quantities(record) else "reconciled_empty")
        record_restoration(record, cart)
        record.pop("frame", None)


def partial_additions(record, cart):
    actual = cart_quantities(cart)
    baseline = baseline_quantities(record)
    target = target_quantities(record)
    if (actual is None or any(actual.get(key, 0) < qty for key, qty in baseline.items())
            or any(qty > target.get(key, 0) for key, qty in actual.items())):
        return {}
    return {key: qty - before for key, qty in actual.items() if qty > (before := baseline.get(key, 0))}


def acknowledge(record, value):
    require_fields(value, ("action", "frame_id", "plugin_id", "tool", "arguments",
                           "dispatched_at", "observed_at", "result_source", "is_error", "invocation_id", "cart"))
    status, pending = record["status"], record.get("frame")
    if status not in WRITE_PHASES or pending is None:
        raise ValueError("no original hosted Oda mutation is awaiting its response")
    match_frame(pending, value)
    invocation = value["invocation_id"]
    if (value["tool"] != pending["tool"] or value["result_source"] != "original_attached_mutation_response"
            or type(value["is_error"]) is not bool
            or (invocation is not None and (not isinstance(invocation, str)
                or not 1 <= len(invocation) <= 200 or not invocation.isprintable()))
            or hosted_oda.arguments_digest(value["arguments"]) != hosted_oda.arguments_digest(pending["arguments"])):
        raise ValueError("the response does not belong to the original hosted Oda mutation")
    dispatched = hosted_oda.response_time(value["dispatched_at"])
    observed = hosted_oda.response_time(value["observed_at"])
    if (not hosted_oda.response_time(pending["issued_at"]) <= dispatched < hosted_oda.response_time(pending["expires_at"])
            or not dispatched <= observed <= now()):
        raise ValueError("the original hosted Oda dispatch time could not be verified")
    added = status == "awaiting_add_response"
    result = hosted_oda.provider_fields(value["cart"])
    if value["is_error"]:
        if result is not None:
            raise ValueError("a confirmed Oda provider error has no successful cart response")
        matches = False
    else:
        validate_cart(result)
        matches = cart_matches(result, record, added)
        if "menu" in record:
            menu = record["menu"]
            if added:
                if not matches:
                    # An original successful response can prove a bounded partial
                    # effect. It never permits another add, only verified cleanup.
                    if partial := partial_additions(record, result):
                        menu["partial_add_quantities"] = partial
                        matches = True
                if matches:
                    menu["add_reply_prices"] = observed_menu_prices(menu, result)
            elif matches:
                menu["remove_reply_amounts_ore"] = hosted_oda_menu.cart_amounts(result)
                if "baseline_cart" in menu:
                    baseline = menu["baseline_cart"]
                    menu["remove_reply_lines_match"] = hosted_oda_menu.cart_snapshot(result, baseline=baseline)["lines"] == baseline["lines"]
    step = "add" if added else "remove"
    record[step + "_response"] = {
        "frame_id": pending["frame_id"], "dispatched_at": dispatched.isoformat(), "observed_at": observed.isoformat(),
        "arguments_sha256": hosted_oda.arguments_digest(pending["arguments"]),
        "response_sha256": cart_response_digest(value["cart"]),
        "invocation_sha256": hosted_oda.arguments_digest(invocation) if invocation is not None else None,
        "is_error": value["is_error"]}
    record.pop("recovery_read", None)
    record.pop("recovery_observation", None)
    if matches:
        record["status"] = "verify_" + step
        record["frame"] = frame(record)
    else:
        record["status"] = step + "_response_unverified"
        record.pop("frame", None)


def status_view(record):
    linked_undo = "restores_operation_id" in record
    result = {"ok": True, "status": record["status"], "operation_id": record["operation_id"],
              "source_commit": record["build"]["source_commit"],
              "add_acknowledged": "add_response" in record and not linked_undo,
              "remove_acknowledged": "remove_response" in record,
              "evidence": hosted_oda.EVIDENCE, "backend_freshness": "unverified", "dispatch": False}
    protocol = order_change(record)
    if protocol:
        result.update(protocol.view(record))
    elif "delivery" in record:
        delivery = record["delivery"]
        for field in ("slot_ref", "review", "review_digest", "reservation", "reconciled_at", "handoff",
                      "original_cart_still_matches", "review_expires_at", "observed_current_delivery",
                      "observed_address_changed", "owner_accepted_unknown_at"):
            if field in delivery:
                result[field] = delivery[field]
        if "handoff" in result:
            result["handoff"] = {**result["handoff"], "owner_completion_current": False}
        if "checkout" in delivery:
            checkout = delivery["checkout"]
            review = checkout["review"]
            if "attempt_id" in checkout:
                result["checkout_attempt_id"] = checkout["attempt_id"]
            result["native_report_recorded"] = "native_report_id" in checkout
            if "vipps_request" in checkout:
                result["vipps_phone_request_issued"] = True
                result["vipps_phone_request_observed"] = "observed_at" in checkout["vipps_request"]
            result["checkout_review_amount_scope"] = "attached_app_cart_only" if delivery.get("owner_handoff") else "shop_payable"
            result["checkout_review"] = {field: review[field] for field in (
                "url", "delivery", "products", "amounts", "payable_ore", "payment_method", "masked_card", "control",
                "maximum_payable_ore", "order_id", "revised_total_ore", "dietary_check") if field in review}
            if (review.get("payment_method") == "vipps" and "addition" not in delivery
                    and "vipps_retry" not in record.get("frame", {})
                    and record["status"] in {"checkout_dispatched", "checkout_owner_pending", "checkout_readback"}):
                result["checkout_followup"] = (
                    "For private browser takeover, tell the owner to select Return control and, if the Dot still "
                    "shows Waiting for you, send 'Ferdig' (Done). Resume as soon as control returns. "
                    "On this operation, use recheck_checkout with the original Oda confirmation if unlinked, then "
                    "observe_checkout_order with the signed-in receipt and fresh app reads. Record the merchant "
                    "evidence before a planned cancellation. A chat reply or phone approval is not a receipt. "
                    "If already cancelled, reconcile that same order without repeating checkout or cancellation.")
            if "result" in checkout:
                result["checkout_order"] = checkout["result"]
            if record["status"] == "checkout_not_submitted":
                result["checkout_unsubmitted_reason"] = checkout["unsubmitted_reason"]
            if record["status"] in {"checkout_archived_unknown", "checkout_order_resolved_by_merchant"}:
                result["checkout_archive"] = checkout["archive_observation"]
        if record["status"] in {"delivery_dispatched", "checkout_dispatched"}:
            result["pending_response"] = {key: record["frame"][key] for key in ("frame_id", "issued_at", "expires_at")}
        if record["status"] in hosted_oda_delivery.FINISHED:
            result["delivery_evidence_scope"] = "historical_observation"
            result["original_dispatch_outcome"] = (
                "acknowledged" if delivery.get("acknowledged") else "unknown" if "dispatch_expires_at" in delivery else "none")
            if record["status"] in {"checkout_confirmed", "checkout_order_inactive", "checkout_order_observed_changed", "checkout_order_resolved_by_merchant"}:
                result["original_dispatch_outcome"] = "merchant_order_observed"
            elif record["status"] == "checkout_not_submitted":
                result["original_dispatch_outcome"] = "reported_not_submitted"
            elif record["status"] == "checkout_archived_unknown":
                result["original_dispatch_outcome"] = ("merchant_order_observed"
                                                       if "result" in checkout and "addition" not in delivery else "unknown")
    elif "menu" in record:
        menu = record["menu"]
        result["menu_ref"] = menu["source"]["menu_ref"]
        result["mode"] = MENU_MODES[menu["mode"]]
        if "selected_requirement_ids" in menu:
            result.update(shopping_scope="selected_ingredients", selected_requirement_ids=menu["selected_requirement_ids"])
        fields = ("delivery_slot_selected", "baseline_amounts_ore", "remove_reply_amounts_ore", "restored_amounts_ore",
                  "remove_reply_lines_match", "restored_lines_match")
        if not linked_undo:
            fields += ("observed_at", "quote", "review_digest", "add_reply_prices", "cart_review", "cart_url",
                       "partial_add_quantities", "cart_price_review")
            if record["status"] == "added":
                result["cart_recovery_guidance"] = ("Recheck the original cart on this operation if the products or quantities differ. "
                                                    "Explain any difference. Use remove only for a verified restoration at the owner's request.")
            if can_review_cart_prices(record):
                result["cart_price_review_start"] = "review_cart_prices"
                if "price_read" in record:
                    result["pending_cart_price_read"] = {k: record["price_read"][k] for k in ("frame_id", "expires_at")}
        for field in fields + ("candidates",) if record["status"] == "menu_choices" else fields:
            if field in menu:
                result[field] = menu[field]
        if "restored_amounts_ore" in menu:
            result["restoration_amounts_match"] = (menu["baseline_amounts_ore"] == menu["restored_amounts_ore"]
                and menu.get("remove_reply_amounts_ore", menu["restored_amounts_ore"]) == menu["baseline_amounts_ore"])
        if linked_undo:
            result["restores_operation_id"] = record["restores_operation_id"]
        elif record["status"] == "applied":
            result["cart_evidence_scope"] = "historical_application"
        elif record["status"] == "unchanged":
            result["cart_evidence_scope"] = "historical_cart_read"
            if result["mode"] == "compare":
                result["cart_evidence_scope"] = ("selected_ingredients_cart_comparison" if "selected_requirement_ids" in menu
                                                 else "menu_cart_comparison")
    else:
        result["product_id"] = record["product_id"]
    if record["status"] in WRITE_PHASES:
        result["pending_response"] = {key: record["frame"][key] for key in ("frame_id", "issued_at", "expires_at")}
    if record["status"] == "verify_remove":
        result["independent_cart_read_required"] = True
    if "recovery_observation" in record:
        result["recovery_observation"] = record["recovery_observation"]
    if record.get("maintenance_deferred") is True or record.get("checkout_recovery_deferred") is True:
        result["maintenance_deferred"] = True
    return result


def advance(record, action):
    status = record["status"]
    if action == "add" and status == "baseline_verified":
        record["status"] = "checking_add"
    elif action == "remove" and status == "added":
        record["status"] = "checking_remove"
        record.pop("maintenance_deferred", None)
    elif action == "retry_read" and status in {"reading_baseline", "checking_add", "checking_remove", *READBACK, "menu_search"}:
        pass  # Only an observation can be reissued.
    elif action == "abort" and (status in BEFORE_WRITE or
                               ("restores_operation_id" in record and status in {"checking_remove", "added"})):
        record["status"] = "aborted"
        record.pop("frame", None)
        if "menu" in record:
            record["menu"].pop("observations", None)
            record["menu"].pop("candidates", None)
        return
    else:
        raise ValueError("the hosted Oda cart stage does not allow this action; inspect the original operation")
    record.pop("recovery_read", None)
    record["frame"] = frame(record)


def continue_from_other_build(record, action):
    if "reduction" in record:
        return ("reduction_readback_build" in record and record["status"] == "reduction_readback"
                and action in REDUCTION_READBACK_ACTIONS
                and now() >= hosted_oda.response_time(record["reduction"].get("dispatch_expires_at")))
    if "checkout" in record.get("delivery", {}):
        return record.get("checkout_recovery_deferred") is True and action in hosted_oda_delivery.checkout.RECOVERY_ACTIONS
    if record.get("maintenance_deferred") is not True:
        return False
    if action in {"review_cart_prices", "observe_cart_prices", "approve_cart_prices"} or (
            action == "retry_read" and "price_read" in record):
        return can_review_cart_prices(record)
    if action in {"acknowledge", "recheck", "observe_recovery", "defer"}:
        return True
    if action == "abort":
        # Deferring the linked undo's pre-write check retired its sole frame.
        return "restores_operation_id" in record and record["status"] == "added"
    return action in {"observe", "retry_read"} and record["status"] in READBACK


def defer_maintenance(record):
    status = record["status"]
    if status in FINISHED | BEFORE_WRITE:
        raise ValueError("the hosted Oda cart stage does not allow deferring maintenance")
    if status in WRITE_PHASES and now() < hosted_oda.response_time(record["frame"]["expires_at"]):
        raise ValueError("wait for the original hosted Oda frame to expire before deferring")
    if status == "checking_remove":
        # No inverse has been granted. Retire its read so maintenance cannot
        # race a caller still holding the original pre-delete frame.
        record.pop("frame")
        record["status"] = "added"
    record["maintenance_deferred"] = True


def menu_request_matches(value, source):
    return (value["planning_home"] == source["home"]
            and all(value[key] == source[key] for key in ("menu_ref", "list_ref", "stock_ref")))


def initial_record(action, value, account, locks):
    if action == "begin":
        return {"product_id": value["product_id"], "account": account, "status": "reading_baseline"}
    selection = value.get("selected_requirement_ids")
    context = locks.enter_context(hosted_oda_menu.source(value["planning_home"], DOT_WORKSPACE, selection))
    if not menu_request_matches(value, context["binding"]):
        raise ValueError("use current menu, shopping list and stock references from the original planning home")
    mode = value["mode"]
    preserve = value.get("preserve_existing", mode == "compare")
    if preserve and mode != "compare":
        mode += "_existing"
    elif mode == "keep":
        mode = "keep_empty"
    menu = {"source": context["binding"], "mode": mode, "preserve_existing": preserve,
            "search_arguments": hosted_oda_menu.search_arguments(context)}
    if selection is not None:
        menu["mode"] = "selected_" + mode
        menu["selected_requirement_ids"] = selection
    if len(context["requirements"]) > hosted_oda_menu.SEARCH_BATCH_SIZE:
        menu["weekly_review"] = True
    return {"account": account, "status": "menu_search", "menu": menu}


def approve_menu(record, value, locks):
    if record["status"] != "menu_review" or record["menu"]["review_digest"] != value["review_digest"]:
        raise ValueError("approve the exact Oda menu package and merchandise price review")
    approved_menu_source(record, locks)
    menu = record["menu"]
    menu["package_descriptions"] = selected_package_descriptions(menu["quote"], menu["candidates"])
    menu.pop("observations")
    menu.pop("candidates")
    record["status"] = "reading_baseline"
    record["frame"] = frame(record)


def archive_record(directory, record):
    path = directory / (record["operation_id"] + ".json")
    if not os.path.lexists(path):
        write_json(path, record)
    elif read_private(path, JOURNAL_LIMIT) != record:
        raise ValueError("the original hosted Oda cart history changed")


def validate_undo_baseline(menu):
    amounts = menu["baseline_amounts_ore"]
    require_fields(amounts, hosted_oda.BREAKDOWN_FIELDS)
    if any(type(amount) is not int for amount in amounts.values()):
        raise ValueError("invalid Oda baseline amounts")
    if "baseline_cart" not in menu and menu["mode"] not in {"keep_existing", "selected_keep_existing"}:
        return
    baseline = menu["baseline_cart"]
    require_fields(baseline, ("lines", "amounts_ore"))
    lines = baseline["lines"]
    if (not isinstance(lines, dict) or len(lines) > hosted_oda_menu.MAX_BASELINE_LINES
            or baseline["amounts_ore"] != amounts):
        raise ValueError("invalid Oda baseline cart")
    for identity, line in lines.items():
        require_fields(line, ("name", "quantity", "package", "package_price_ore", "details_sha256", "amount_ore"))
        product_id = int(identity)
        if (not provider_id(product_id) or str(product_id) != identity
                or type(line["quantity"]) is not int or line["quantity"] <= 0
                or type(line["amount_ore"]) is not int or line["amount_ore"] < 0):
            raise ValueError("invalid Oda baseline cart line")
    if sum(line["amount_ore"] for line in lines.values()) != amounts["subtotal"]:
        raise ValueError("invalid Oda baseline merchandise subtotal")


def initial_restoration(original, original_id, owner, plugin, generation):
    verify_record(original)
    menu = (original or {}).get("menu", {})
    add_response = (original or {}).get("add_response", {})
    if (not original or original["operation_id"] != original_id or original["status"] != "applied"
            or original["owner"] != owner or original["plugin_id"] != plugin
            or original.get("add_write_generation") != generation
            or MENU_MODES.get(menu.get("mode")) != "keep" or not menu.get("applied_cart_sha256")
            or menu.get("partial_add_quantities") or not isinstance(add_response, dict) or add_response.get("is_error") is not False):
        raise ValueError("restore the latest verified Oda menu that added packages on this original connection")
    try:
        require_fields(menu["source"]["menu_ref"], ("menu_id", "revision", "digest"))
        validate_undo_baseline(menu)
        quote = menu["quote"]
        scoped = "selected_requirement_ids" in menu or "selected_requirement_ids" in quote
        shared = any("shared_requirements" in row for row in quote["items"])
        if (scoped or shared) and menu["review_digest"] != menu_review_digest(original, menu, quote):
            raise ValueError("the saved ingredients differ from the approved review")
        if scoped and (menu["selected_requirement_ids"] != quote["selected_requirement_ids"]
                       or menu["selected_requirement_ids"] != sorted(covered_menu_choices(quote))):
            raise ValueError("the selected ingredients differ from the approved review")
        approved_add = mutation_arguments(original, 1)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("the original hosted Oda menu receipt is invalid") from None
    if not approved_add["operations"] or add_response.get("arguments_sha256") != hosted_oda.arguments_digest(approved_add):
        raise ValueError("the original hosted Oda menu receipt is invalid")
    mode = "selected_restore_from_receipt" if "selected_requirement_ids" in menu else "restore_from_receipt"
    return {"account": original["account"], "status": "checking_remove", "restores_operation_id": original_id,
            "add_response": add_response, "menu": {**menu, "mode": mode}}


def ledger_value(authority, record, recovery_version=hosted_oda_delivery.checkout.CHECKOUT_RECOVERY_JOURNAL_VERSION):
    value = {**authority, "current": record}
    if recovery_version is not None and record["status"] in hosted_oda_delivery.checkout.PENDING:
        value["checkout_recovery_version"] = recovery_version
    weekly = record.get("menu", {}).get("weekly_review")
    limit = JOURNAL_LIMIT if weekly else LEGACY_JOURNAL_LIMIT
    if record["status"] in BEFORE_WRITE:
        limit -= 512 * 1024 if weekly else JOURNAL_ENDING_RESERVE
    size = len((json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode())
    if size > limit:
        raise ValueError("the Oda shopping review exceeds its journal limit; the original operation is unchanged")
    return value


def write_record(ledger, authority, record, *, recovery_version=hosted_oda_delivery.checkout.CHECKOUT_RECOVERY_JOURNAL_VERSION):
    write_json(ledger, ledger_value(authority, record, recovery_version))


class WorkspaceJournal:
    def __init__(self, state, directory, anchor, ledger, saved):
        self.state, self.directory, self.anchor, self.ledger = state, directory, anchor, ledger
        self.owner, self.saved = str(state), saved

    def receipt(self, operation):
        path = self.directory / (operation + ".json")
        return read_private(path, JOURNAL_LIMIT) if os.path.lexists(path) else None

    def archive(self, record):
        archive_record(self.directory, record)

    def save(self, authority, record, grants_action):
        write_record(self.ledger, authority, record)
        if grants_action:
            write_json(self.anchor, authority)
            write_json(self.state / GENERATION_NAME, authority)
        elif ("menu" in record or "delivery" in record or order_change(record)) and record["status"] in FINISHED:
            self.archive(record)
            write_json(self.ledger, {**authority, "current": None})


@contextmanager
def workspace_transaction(state, directory, initialize):
    with registry(state, directory, initialize=initialize) as artifacts:
        yield WorkspaceJournal(state, directory, *artifacts)


def advance_cart(record, value, key, locks):
    action = value["action"]
    if action in {"review_cart_prices", "observe_cart_prices", "approve_cart_prices"}:
        review_cart_prices(record, value, key)
        return
    if action == "retry_read" and "price_read" in record and can_review_cart_prices(record):
        original = record["price_read"]
        if now() >= hosted_oda.response_time(original["expires_at"]):
            raise ValueError("the cart price read expired; review the current Oda terms again")
        record["price_read"] = {**frame(record), "expires_at": original["expires_at"]}
        return
    if "menu" in record and record["status"] == "added":
        record.pop("price_read", None)
        record["menu"].pop("cart_price_review", None)
    if action in {"observe", "observe_menu_search", "observe_recovery"}:
        value = provider_observations(value)
    if action == "observe":
        observe(record, value, key, locks)
    elif action == "observe_menu_search":
        observe_menu_search(record, value, key, locks)
    elif action == "select_menu":
        select_menu(record, value["choices"], locks)
    elif action == "approve_menu":
        approve_menu(record, value, locks)
    elif action == "acknowledge":
        acknowledge(record, value)
    elif action == "recheck" and record["status"] in NEEDS_RECOVERY | READBACK | {"added"}:
        if record["status"] in READBACK:
            record.pop("frame", None)
        record["recovery_read"] = frame(record)
    elif action == "observe_recovery":
        observe_recovery(record, value, key)
    elif action == "defer":
        defer_maintenance(record)
    else:
        advance(record, action)


def run(state, directory, operation_id, value, plugin, build, *, library_transaction=None):
    action = value.get("action") if isinstance(value, dict) else None
    checkout = hosted_oda_delivery.checkout
    new_cart = action in ("begin", "begin_menu")
    new_addition = action == "begin_vipps_addition"
    new_delivery = new_addition or action in ("begin_delivery", "begin_checkout", *checkout.NATIVE_START)
    new_order_change = next((protocol for protocol in ORDER_CHANGES.values() if action == protocol.START), None)
    authorizing = new_cart or new_delivery or new_order_change is not None
    beginning = authorizing or action == "restore_menu"
    if action == "begin":
        require_fields(value, ("action", "product_id", "isolated_new_cart", "authorized_addresses"))
        if not provider_id(value["product_id"]) or value["isolated_new_cart"] is not True:
            raise ValueError("the owner must designate an isolated new cart and one exact Oda product")
    elif action == "begin_menu":
        fields = ("action", "planning_home", "menu_ref", "list_ref", "stock_ref", "mode", "authorized_addresses")
        if "selected_requirement_ids" in value:
            value = {**value, "selected_requirement_ids": selected_row_ids(value["selected_requirement_ids"])}
            fields += ("selected_requirement_ids",)
        if value.get("mode") == "compare":
            require_fields(value, fields)
        else:
            fields += ("isolated_new_cart",)
            require_fields(value, fields + ("preserve_existing",) if "preserve_existing" in value else fields)
            if value["isolated_new_cart"] is not True or value["mode"] not in ("keep", "restore"):
                raise ValueError("designate an ordinary Oda cart and choose keep or restore for this menu operation")
            if type(value.get("preserve_existing", False)) is not bool:
                raise ValueError("preserve_existing must be true or false")
    elif action == "restore_menu":
        require_fields(value, ("action", "applied_operation_id"))
        original_id = value["applied_operation_id"]
        if (not isinstance(original_id, str) or original_id == operation_id
                or str(uuid.UUID(original_id)) != original_id):
            raise ValueError("restoration requires a new UUID and the exact applied Oda menu UUID")
    elif action == "select_menu":
        require_fields(value, ("action", "choices"))
    elif action == "approve_menu":
        require_fields(value, ("action", "review_digest"))
    elif action == "approve_cart_prices":
        require_fields(value, ("action", "review_digest", "approved_cart_total_ore"))
    elif new_addition:
        require_fields(value, ("action", "base_operation_id", "product_id", "maximum_payable_ore", "authorized_addresses"))
        base_id = value["base_operation_id"]
        if (not isinstance(base_id, str) or base_id == operation_id or str(uuid.UUID(base_id)) != base_id
                or not provider_id(value["product_id"]) or not provider_id(value["maximum_payable_ore"])):
            raise ValueError("use the original Oda checkout UUID, an exact added package and the owner's positive extra limit in øre")
    elif new_delivery:
        fields = ("action", "slot_ref", "authorized_addresses")
        if action == "begin_checkout":
            fields += ("payment_method",)
            if "owner_handoff" in value:
                fields += ("owner_handoff",)
                if value["owner_handoff"] is not True:
                    raise ValueError("omit owner_handoff for a checkout review without takeover")
        if action == "begin_vipps_checkout":
            fields += ("maximum_payable_ore",)
        if action == "begin_saved_card_checkout" and "card_last4" in value:
            checkout.card_suffix(value["card_last4"])
            fields += ("card_last4",)
        require_fields(value, fields)
        if action == "begin_checkout" and value["payment_method"] not in ("saved_card", "vipps"):
            raise ValueError("Oda checkout handoff supports saved_card or vipps")
        if action == "begin_vipps_checkout" and not provider_id(value["maximum_payable_ore"]):
            raise ValueError("record the owner's positive Oda Vipps limit in øre")
    elif action == "approve_delivery":
        require_fields(value, ("action", "review_digest"))
    elif action in checkout.NATIVE_APPROVE:
        fields = ("action", "review_digest", "approved_total_ore")
        require_fields(value, fields + (("dietary_review_digest",) if "dietary_review_digest" in value else ()))
    elif new_order_change:
        new_order_change.begin(value, None)
    elif any(action in protocol.ACTIONS for protocol in ORDER_CHANGES.values()):
        pass
    elif action == "accept_delivery_current":
        require_fields(value, ("action", "review_digest", "owner_accepted_unknown", "original_executor_stopped"))
    elif action not in ("observe", "acknowledge", "observe_recovery", "observe_cart_prices", "observe_menu_search", "observe_delivery", "acknowledge_delivery",
                       "observe_vipps_addition", "request_vipps_phone", "observe_vipps_phone_request",
                       "prepare_vipps_retry", "observe_vipps_retry", "recheck_checkout", "observe_checkout_order",
                       "recheck_checkout_unsubmitted", "observe_checkout_unsubmitted",
                       "recheck_checkout_archive", "observe_checkout_archive"):
        require_fields(value, ("action",))

    build = {field: build[field] for field in ("source_commit", "source_sha256", "installed_runtime_sha256")}
    transaction = (workspace_transaction(state, directory, authorizing) if library_transaction is None
                   else nullcontext(library_transaction))
    with transaction as store, ExitStack() as locks:
        owner, saved = store.owner, store.saved
        account = account_fingerprint(value["authorized_addresses"], saved["key"]) if authorizing else None
        current = saved["current"]
        if current is not None and current["operation_id"] == operation_id:
            record = current
        else:
            record = store.receipt(operation_id)
            verify_record(record)
            if record is not None and (record["operation_id"] != operation_id or record["status"] not in FINISHED):
                raise ValueError("the original hosted Oda cart history changed")
        if record is not None and (record["owner"] != owner or record["plugin_id"] != plugin):
            raise ValueError("this operation belongs to the original hosted Oda household and plugin")

        if action == "status" or (beginning and record is not None):
            if record is None:
                raise ValueError("hosted Oda cart operation not found in its original registry")
            if action == "begin" and (record.get("product_id") != value["product_id"]
                                      or not hmac.compare_digest(record["account"], account)):
                raise ValueError("the operation ID belongs to a different product or account")
            if action == "begin_menu" and ("menu" not in record or "restores_operation_id" in record
                                          or value["mode"] != MENU_MODES[record["menu"]["mode"]]
                                          or value.get("preserve_existing", value["mode"] == "compare") != record["menu"].get("preserve_existing", False)
                                          or value.get("selected_requirement_ids") != record["menu"].get("selected_requirement_ids")
                                          or not menu_request_matches(value, record["menu"]["source"])
                                          or not hmac.compare_digest(record["account"], account)):
                raise ValueError("the operation ID belongs to a different saved menu or account")
            if action == "restore_menu" and record.get("restores_operation_id") != original_id:
                raise ValueError("the operation ID belongs to a different original menu restoration")
            if new_order_change and not new_order_change.matches(record, value, account):
                raise ValueError("the operation ID belongs to a different Oda order change or account")
            if new_addition:
                delivery = record.get("delivery", {})
                target = delivery.get("addition", {})
                if (target.get("base_operation_id") != base_id or target.get("product_id") != value["product_id"]
                        or delivery.get("maximum_payable_ore") != value["maximum_payable_ore"]
                        or not hmac.compare_digest(record["account"], account)):
                    raise ValueError("the operation ID belongs to a different Oda order addition")
            elif new_delivery and ("addition" in record.get("delivery", {})
                                 or record.get("delivery", {}).get("slot_ref") != value["slot_ref"]
                                 or record["delivery"].get("payment_method") != checkout.NATIVE_START.get(action, value.get("payment_method"))
                                 or checkout.native_method(record["delivery"]) != checkout.NATIVE_START.get(action)
                                 or record["delivery"].get("card_last4") != value.get("card_last4")
                                 or record["delivery"].get("maximum_payable_ore") != value.get("maximum_payable_ore")
                                 or record["delivery"].get("owner_handoff", False) != value.get("owner_handoff", False)
                                 or not hmac.compare_digest(record["account"], account)):
                raise ValueError("the operation ID belongs to a different delivery window or account")
            return status_view(record)
        delivery_dispatch = False
        retry_frame = record.get("frame", {}).get("vipps_retry", {}) if record else {}
        approved_retry_build = action == "observe_vipps_retry" and retry_frame.get("build") == build
        if beginning:
            if current is not None:
                if current["status"] not in FINISHED:
                    raise ValueError("an original hosted Oda cart operation still owns this registry")
                store.archive(current)
            if new_addition:
                original = store.receipt(base_id)
                verify_record(original)
                initial = checkout.begin_addition(value, original, account, owner, plugin)
            elif new_delivery:
                initial = hosted_oda_delivery.begin(value, account)
            elif new_order_change:
                initial = new_order_change.begin(value, account)
            elif new_cart:
                initial = initial_record(action, value, account, locks)
            else:
                initial = initial_restoration(store.receipt(original_id), original_id, owner, plugin, saved["write_generation"])
            record = {"operation_id": operation_id, "owner": owner, "plugin_id": plugin, "build": build, **initial}
            frame_protocol = hosted_oda_delivery if new_delivery else new_order_change
            record["frame"] = frame_protocol.frame(record) if frame_protocol else frame(record)
        elif (record is None or record is not current
                or (record["build"] != build and library_transaction is None and not approved_retry_build
                    and not continue_from_other_build(record, action))):
            # The Library authenticates every record to the same clean, portable
            # program, including its locked dependencies and Python. Its original
            # issuing runtime stays in the record across a cold reinstall.
            raise ValueError("use the original active hosted Oda operation and installed build")
        elif protocol := order_change(record):
            if (protocol is hosted_oda_reduction and "reduction_readback_build" in record
                    and record["reduction_readback_build"] != build):
                if action in {"observe_order_reduction", "archive_order_reduction_unknown"}:
                    raise ValueError("use a fresh Oda reduction read frame or archive preview from the selected recovery build")
                record["reduction"].pop("archive_review", None)
                record["reduction_readback_build"] = build
            delivery_dispatch = protocol.advance(record, provider_observations(value), saved["key"])
        elif "delivery" in record:
            if record["status"] in checkout.PENDING:
                checkout.migrate_retirement(record["delivery"]["checkout"], saved.get("checkout_recovery_version"))
            if action == "prepare_vipps_retry" and record["status"] == "checkout_readback":
                checkout.start_vipps_retry(record, value, build)
            elif action != "observe_vipps_retry" or approved_retry_build:
                delivery_dispatch = hosted_oda_delivery.advance(record, provider_observations(value), saved["key"])
                if approved_retry_build and delivery_dispatch:
                    record["build"] = build
            else:
                raise ValueError("observe the Oda retry from the installed build that issued its read frame")
        else:
            advance_cart(record, value, saved["key"], locks)

        dispatch = delivery_dispatch or (action == "observe" and record["status"] in WRITE_PHASES)
        owner_handoff_ready = action == "observe_delivery" and record["status"] == "checkout_owner_pending"
        grants_action = dispatch or owner_handoff_ready
        generation = saved["write_generation"] + int(grants_action)
        if dispatch and record["status"] == "awaiting_add_response" and "menu" in record:
            record["add_write_generation"] = generation
        authority = {"key": saved["key"], "write_generation": generation}
        store.save(authority, record, grants_action)
        result = status_view(record)
        if record["status"] == "checkout_review":
            method = checkout.native_method(record["delivery"])
            result["purchase_approval"] = {
                "action": f"approve_{method}_checkout",
                "instructions": ("Use the owner's existing approval if it covers this exact Oda basket, delivery, "
                                 "payment choice and payable amount under the applicable approval policy. "
                                 "Ask once for any missing or changed terms. Earlier independent orders are a "
                                 "readback baseline. Reconcile any unresolved original checkout first."),
            }
            check = result["checkout_review"].get("dietary_check")
            if check and check["scope"] == "no_verified_profile":
                result["purchase_approval"]["instructions"] = check["guidance"] + (
                    " Confirm the exact Oda basket, delivery, payment choice and amount. "
                    "Reconcile any unresolved original checkout first.")
            elif check and check["review_product_ids"]:
                result["purchase_approval"]["instructions"] = check["guidance"] + " " + result["purchase_approval"]["instructions"]
        if owner_handoff_ready:
            result["handoff"]["owner_completion_current"] = True
            result["owner_handoff_ready"] = True
            result["owner_handoff_admit_by"] = record["delivery"]["checkout"]["dispatch_expires_at"]
        if "price_read" in record and action in {"review_cart_prices", "approve_cart_prices", "retry_read"}:
            result["hosted_request"] = record["price_read"]
        elif action == "recheck" and "delivery" not in record and not order_change(record):
            result["hosted_request"] = record["recovery_read"]
        elif action not in {"defer", "defer_checkout", "observe_recovery", "observe_vipps_phone_request"} and "frame" in record:
            result.update(hosted_request=record["frame"], dispatch=dispatch)
        return result

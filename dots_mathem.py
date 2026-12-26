"""Installed Mathem household using the Dot's attached MCP app and native browser.

One foreground process owns each command until its final JSONL result. The
ordinary retail core owns product, delivery and payment decisions and journals.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo

from clients import dots, dots_session
from core import HouseholdError, StateStore, cart_contents
import dots_mathem_rebind
from install import chatgpt_plugin_id
import on_demand
from retail_mcp import MATHEM_ENDPOINT, REQUIRED_TOOLS, RetailMcpClient, RetailPreDispatchError
from runtime_ownership import file_lock
from service import Application
from service_common import require_provider_identity


ACTIONS = ("init", "call", "receipt")
ORIGIN = "https://www.mathem.se"
MAX_STATE = on_demand.MAX_HOUSEHOLD_STATE
CART_URLS = {ORIGIN + "/se/cart/", ORIGIN + "/se/cart"}
APP_WRITES = {"manipulate_cart", "select_delivery_slot"}
RESTORE_LIBRARY_REGISTRATION = (
    "Restore this home's original Mathem registration from its private backup, or use a clean "
    "planning home on the original build. In the clean home, reopen the existing "
    "private Library file with native-mathem library-bind using its original library_file_id, "
    "registration_file and checkpoint_file."
)
CONNECT_GUIDE = (
    "In the original signed-in Mathem tab open /se/account/delivery/. Read the actual absolute address edit "
    "links. Open the ordinary full cart at /se/cart/; follow Fortsätt till varukorgen if needed. Read all "
    "cart rows from this original cart, including each product ID from its own product link and its actual "
    "integer quantity. Return {signed_in,account_url,address_edit_urls,cart_url,ordinary_cart,complete,items}. "
    "Use [] only for a verified empty cart; do not modify the cart or reserve a delivery."
)
MAX_LINE = 8 * 1024 * 1024
COMMAND_SECONDS = 600
LOCAL_OPERATIONS = {"health", "status", "setup", "profile", "recipes", "menu", "feedback",
                    "pantry", "recurring", "product_favorites", "shopping_list"}
STORE_ACTIONS = {"catalog": {"products", "recipes", "usuals"},
                 "mathem_browser": {"status", "replace_tab"},
                 "products": {"prepare", "get", "apply", "record_ingredients"},
                 "cart": {"get", "change", "ensure", "clear", "sync", "weekly", "reconcile", "reconcile_change", "accept_current"},
                 "delivery": {"list", "options", "select", "reconcile", "accept_current"},
                 "orders": {"list", "get", "cancel_prepare", "cancel_confirm", "cancel_reconcile"},
                 "checkout": {"prepare", "confirm", "reconcile"}}


def discovery(home):
    root = home / "native-mathem"
    return {"command": "native-mathem", "root": str(root), "actions": list(ACTIONS),
            "provider": "mathem", "currency": "SEK", "endpoint": MATHEM_ENDPOINT,
            "enrolled": (root / "config.json").is_file(),
            "shopping_list_quote": ("Read shopping_list get, then call shopping_list quote with its exact menu_ref, "
                                    "list_ref and selected_requirement_ids for measured ingredients. This reads prices only."),
            "store_actions": {operation: sorted(actions) for operation, actions in STORE_ACTIONS.items()}}


def wall_now():
    return datetime.now(timezone.utc)


def frame_live(frame):
    return bool(frame) and wall_now() < dots.timestamp(frame["expires_at"])


def digest(value):
    return dots.digest(dots.encoded(value))


def read_record(path, maximum=MAX_LINE):
    return on_demand._json(on_demand._read_file(path, maximum))


def cart_target(config):
    binding = config["browser_binding"]
    return digest({key: binding[key] for key in ("origin", "account_sha256", "cart_context_sha256")})


def library_marker(registry, config):
    return registry / (cart_target(config) + ".mathem-library.json")


def has_retained_library_key(home):
    # Only inspect names in this installation. A cold bind retains this file even without a native root.
    with os.scandir(home) as entries:
        return any(re.fullmatch(r"mathem-shopping-[0-9a-f]{64}\.key", entry.name) for entry in entries)


def require_direct_workspace(home):
    if os.path.lexists(home / "native-mathem-library.json"):
        raise HouseholdError("open tools.native_mathem to continue with the enrolled private Library journal")
    if has_retained_library_key(home):
        raise HouseholdError(RESTORE_LIBRARY_REGISTRATION)


def configuration(value, *, accept_plugin_link=False):
    required = {"household", "plugin_id", "selected_address_id", "browser_binding"}
    dots.object_fields(value, required | {"target_registry"}, required)
    binding = value["browser_binding"]
    keys = {"origin", "browser_id", "tab_id", "account_sha256", "cart_context_sha256"}
    dots.object_fields(binding, keys, keys)
    for label, text in (("household", value["household"]),
                        ("browser_id", binding["browser_id"]), ("tab_id", binding["tab_id"])):
        if not isinstance(text, str) or not 1 <= len(text) <= 200 or text != text.strip() or not text.isprintable():
            raise ValueError(f"Mathem needs a bounded {label}")
    plugin = chatgpt_plugin_id(value["plugin_id"])
    if plugin is None:
        raise ValueError("use the installed official Mathem plugin entry ID or its ChatGPT plugin details link")
    if plugin != value["plugin_id"] and not accept_plugin_link:
        raise ValueError("restore the installed official Mathem plugin entry ID")
    if binding["origin"] != ORIGIN or any(not isinstance(binding[key], str) or not re.fullmatch(r"[a-f0-9]{64}", binding[key])
                                          for key in ("account_sha256", "cart_context_sha256")):
        raise ValueError("Mathem needs its signed-in browser, account and ordinary cart binding")
    reference = value["selected_address_id"]
    if type(reference) is not int or not 0 < reference < 2**53:
        raise ValueError("confirm the selected address ID from the signed-in Mathem account")
    if "target_registry" in value:
        registry = Path(value["target_registry"])
        if (registry.name != ".meal-concierge-dots-targets" or not registry.is_absolute()
                or str(registry.resolve(strict=False)) != value["target_registry"]):
            raise ValueError("use the canonical private native target registry")
        dots.existing_root(registry.parent)
    return {**value, "plugin_id": plugin}


def selected_address(value, expected_id):
    rows = value.get("result") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise HouseholdError("Mathem selected address could not be verified")
    seen, selected = set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise HouseholdError("Mathem address record changed")
        reference = row.get("id")
        if (type(reference) is not int or not 0 < reference < 2**53 or reference in seen
                or type(row.get("isSelected")) is not bool):
            raise HouseholdError("Mathem address ids or selection changed")
        seen.add(reference)
        if row["isSelected"]:
            selected.append(reference)
    if selected != [expected_id]:
        raise HouseholdError("select the enrolled address in the original Mathem account")
    return value


def validate_cart(cart):
    if (not isinstance(cart, dict) or not isinstance(cart.get("url"), str) or cart["url"] not in CART_URLS
            or "currency" in cart and cart["currency"] != "SEK"
            or not isinstance(cart.get("groups"), list) or type(cart.get("productQuantityCount")) is not int):
        raise HouseholdError("Mathem must return the original Swedish ordinary cart")
    lines = cart_contents(cart, require_quantities=True)["items"]
    if any(not row["product_id"].isdecimal() for row in lines):
        raise HouseholdError("Mathem cart line identity changed")
    return cart


class AttachedMathem(RetailMcpClient):
    def __init__(self, config, reader, command_id, *, emit, deadline):
        # The parent adapter translates Swedish queries and normalizes prices,
        # weights and delivery slots. Its OAuth/network implementation is unused.
        super().__init__(Path("."), provider="mathem")
        self.config = config
        self.reader = reader
        self.command_id = command_id
        self.emit = emit
        self.deadline = deadline
        self.address_checked_at = None
        self.enrollment_verified_at = None
        self.delivery_ref = None
        self.delivery_candidate = None
        self.store = None
        self.write_call_id = None

    def _exchange(self, operation, arguments, deadline, write, *, browser=False):
        start = datetime.now(timezone.utc)
        deadline = min(self.deadline, deadline, time.monotonic() + 120)
        cancellation_expiry = None
        if operation == "mathem_cancel_submit":
            pending = (self.store.read().get("pending_cancellation") or {}) if self.store is not None else {}
            if pending.get("status") != "clicking" or pending.get("order_id") != arguments.get("order_id"):
                raise RetailPreDispatchError("The exact Mathem cancellation has no active approval")
            cancellation_expiry = dots.timestamp(pending["expires_at"])
            deadline = min(deadline, time.monotonic() + (cancellation_expiry - start).total_seconds())
        lifetime = deadline - time.monotonic()
        if lifetime <= 0:
            raise RetailPreDispatchError("Mathem frame expired before dispatch")
        frame = {"kind": "mathem_browser_request" if browser else "mathem_app_request",
                 "provider": "mathem", "command_id": self.command_id, "call_id": str(uuid.uuid4()),
                 "arguments": arguments, "arguments_sha256": digest(arguments),
                 "emitted_at": start.isoformat(), "expires_at": (start + timedelta(seconds=lifetime)).isoformat(),
                 "effect": "write" if write else "read"}
        if cancellation_expiry is not None:
            frame["expires_at"] = min(start + timedelta(seconds=lifetime), cancellation_expiry).isoformat()
        if browser:
            frame.update(operation=operation, browser_binding=self.config["browser_binding"])
            identity = {"browser_binding": frame["browser_binding"], "operation": operation}
        else:
            frame.update(tool=operation, plugin_id=self.config["plugin_id"], endpoint=MATHEM_ENDPOINT)
            identity = {"plugin_id": frame["plugin_id"], "tool": operation}
        if write:
            self.begin_write(frame, operation)
        try:
            if time.monotonic() >= deadline or cancellation_expiry is not None and wall_now() >= cancellation_expiry:
                raise RetailPreDispatchError("Mathem frame expired before dispatch")
            self.emit(frame)
        except RetailPreDispatchError:
            # This exception from a checkpoint means the host never received
            # the write frame. Every post-emission failure remains uncertain.
            if write:
                self.finish_write(definite_stop=True)
            raise
        try:
            reply = self.reader.line(deadline)
        except (OSError, ValueError, RuntimeError) as error:
            raise HouseholdError("Mathem did not return its original reply; reconcile any dispatched write") from error
        expected = {"reply_to": frame["call_id"], "arguments_sha256": frame["arguments_sha256"], **identity}
        fields = set(expected) | {"observed_at", "isError", "result" if browser else "structuredContent"}
        if not isinstance(reply, dict) or reply.keys() != fields:
            raise HouseholdError("Mathem returned an incomplete host envelope; reconcile any dispatched write")
        try:
            observed = dots.timestamp(reply["observed_at"])
        except (TypeError, ValueError) as error:
            raise HouseholdError("Mathem returned an invalid observation time") from error
        # A whole-second timestamp names a one-second interval. It is usable
        # only for this unique outstanding call; receipt must still arrive
        # strictly before both the monotonic and wall-clock expiry.
        lower = start.replace(microsecond=0) if observed.microsecond == 0 else start
        if (any(reply[key] != value for key, value in expected.items()) or time.monotonic() >= deadline
                or not lower <= observed <= datetime.now(timezone.utc) < dots.timestamp(frame["expires_at"])):
            raise HouseholdError("Mathem response belongs to another frame, tool, account or time")
        result = reply["result" if browser else "structuredContent"]
        if reply["isError"] is not False or not isinstance(result, dict):
            raise HouseholdError("Mathem did not return a successful original result; inspect the original command")
        return result

    def begin_write(self, frame, operation):
        if self.store is None:
            raise RetailPreDispatchError("Mathem writes require the enrolled household journal")
        guard = {"operation_id": self.command_id, "call_id": frame["call_id"], "expires_at": frame["expires_at"]}
        with self.store.locked() as saved:
            if frame_live(saved.get("dots_mathem_live_write")):
                raise RetailPreDispatchError("the original Mathem write frame is still live; read its receipt")
            if operation == "select_delivery_slot":
                slot = self.delivery_candidate
                args = frame["arguments"]
                if (saved.get("dots_mathem_delivery") or slot is None or slot["slot_ref"] != self.delivery_ref
                        or args.get("delivery_slot_id") != slot["provider_slot_id"]
                        or args.get("delivery_address_id", self.config["selected_address_id"]) != self.config["selected_address_id"]):
                    raise RetailPreDispatchError("Mathem delivery no longer matches the original slot and address")
                saved["dots_mathem_delivery"] = {**guard, "candidate": slot}
            saved["dots_mathem_live_write"] = {**guard, "operation": operation}
        self.write_call_id = frame["call_id"]

    def finish_write(self, *, definite_stop=False):
        with self.store.locked() as saved:
            if (saved.get("dots_mathem_live_write") or {}).get("call_id") != self.write_call_id:
                raise HouseholdError("Mathem write receipt no longer matches the original frame")
            del saved["dots_mathem_live_write"]
            if definite_stop and (saved.get("dots_mathem_delivery") or {}).get("call_id") == self.write_call_id:
                del saved["dots_mathem_delivery"]
        self.write_call_id = None

    def finish_browser_frame(self):
        self.finish_write()

    def verify_account(self, deadline, *, force=False):
        if force or self.address_checked_at is None or time.monotonic() - self.address_checked_at >= 60:
            raw = self._exchange("get_delivery_addresses", {}, deadline, False)
            selected_address(raw, self.config["selected_address_id"])
            self.address_checked_at = time.monotonic()

    def probe(self):
        self.verify_account(self.deadline)
        return {"status": "ready", "server": {"name": "Mathem", "endpoint": MATHEM_ENDPOINT}}

    def browser_exchange(self, operation, arguments, *, deadline=None, write=False):
        deadline = self.deadline if deadline is None else deadline
        # The guarded submissions have already verified the account and fresh page.
        if operation not in {"mathem_checkout_submit", "mathem_cancel_submit"}:
            self.verify_account(deadline, force=write)
        return self._exchange(operation, arguments, deadline, write, browser=True)

    def _run(self, tool, arguments, timeout):
        if tool not in REQUIRED_TOOLS:
            raise RetailPreDispatchError("use a supported Mathem store operation")
        deadline = min(self.deadline, time.monotonic() + timeout)
        write = tool in APP_WRITES
        if tool != "get_delivery_addresses":
            try:
                self.verify_account(deadline, force=write)
            except (ValueError, OSError, HouseholdError) as error:
                if write:
                    raise RetailPreDispatchError("Mathem requires its enrolled address before dispatch") from error
                raise
        if (tool == "select_delivery_slot" and self.delivery_candidate and self.delivery_candidate["selected"]
                and set(arguments) == {"delivery_slot_id"}
                and arguments["delivery_slot_id"] == self.delivery_candidate["provider_slot_id"]):
            from core import cart_summary
            from retail_mcp import retail_cart_delivery_matches_slot
            existing = cart_summary(self.call("get_cart", {}, deadline=deadline))
            if not retail_cart_delivery_matches_slot(existing.get("delivery"), self.delivery_candidate, provider="mathem"):
                raise RetailPreDispatchError("Mathem's current cart and selected delivery disagree")
            return {"already_selected": True}
        raw = self._exchange(tool, arguments, deadline, write)
        try:
            result = self._normalize_result(tool, arguments, raw)
        except (KeyError, TypeError, OverflowError, IndexError) as error:
            raise HouseholdError("Mathem returned incompatible result fields; inspect the original operation") from error
        if tool == "get_delivery_slots" and self.delivery_ref:
            matches = [slot for slot in result["slots"] if slot["slot_ref"] == self.delivery_ref]
            if len(matches) == 1:
                self.delivery_candidate = matches[0]
        elif tool == "get_delivery_addresses":
            selected_address(result, self.config["selected_address_id"])
        elif tool in {"get_cart", "manipulate_cart"}:
            validate_cart(result)
            if tool == "manipulate_cart":
                self.finish_write()
        elif tool == "product_search":
            if (arguments.get("queries") != [result.get("query")]
                    or len(raw["result"][0]["products"]) > arguments.get("size", 5)):
                raise HouseholdError("Mathem product search did not match the requested query and size")
        elif tool in {"get_order", "order_tracking"}:
            require_provider_identity(result, str(arguments["order_number"]), tracking=tool == "order_tracking")
            if tool == "get_order" and result.get("currency") != "SEK":
                raise HouseholdError("Mathem order must be in SEK")
        return result


def verify_enrollment(provider):
    from dots_mathem_checkout import ACCOUNT, ADDRESS_LINK

    provider.probe()
    cart = provider.call("get_cart", {})
    result = provider.browser_exchange("mathem_connect", {"instructions": CONNECT_GUIDE})
    keys = {"signed_in", "account_url", "address_edit_urls", "cart_url", "ordinary_cart", "complete", "items"}
    if (result.keys() != keys or result["signed_in"] is not True or result["ordinary_cart"] is not True
            or result["complete"] is not True or result["account_url"] != ACCOUNT
            or not isinstance(result["cart_url"], str) or result["cart_url"] not in CART_URLS):
        raise HouseholdError("verify the original signed-in Mathem account and complete ordinary cart")
    links = result["address_edit_urls"]
    if (not isinstance(links, list) or not 1 <= len(links) <= 100
            or any(not isinstance(link, str) or not ADDRESS_LINK.fullmatch(link) for link in links)
            or len(set(links)) != len(links) or ACCOUNT + f"edit/{provider.config['selected_address_id']}/" not in links):
        raise HouseholdError("Mathem app and signed-in browser do not share the selected address")
    expected = {}
    for row in cart_contents(cart, require_quantities=True)["items"]:
        product = row["product_id"]
        expected[product] = expected.get(product, 0) + row["quantity"]
    observed = {}
    if not isinstance(result["items"], list) or len(result["items"]) > 2048:
        raise HouseholdError("read all Mathem ordinary cart rows")
    for item in result["items"]:
        if not isinstance(item, dict) or item.keys() != {"product_id", "quantity"}:
            raise HouseholdError("Mathem browser cart line is incomplete")
        product, quantity = str(item["product_id"]), item["quantity"]
        if (not re.fullmatch(r"[1-9][0-9]{0,15}", product) or not 0 < int(product) < 2**53
                or type(quantity) is not int or not 1 <= quantity <= 1000000):
            raise HouseholdError("Mathem browser cart product identity or quantity changed")
        observed[product] = observed.get(product, 0) + quantity
    if observed != expected:
        raise HouseholdError("Mathem app and signed-in browser do not share this ordinary cart")
    provider.enrollment_verified_at = time.monotonic()


def settings_for(config):
    return {"provider": "mathem", "household": config["household"], "confirmation_policy": "fresh",
            "checkout_payment": {"method": "saved_card"}}


class MathemApplication(Application):
    managed_delivery_selection = False
    host_recipe_page_provider = "mathem"
    connection_guidance = ("Use this Dot's connected official Mathem app in ChatGPT. If authorization is required, "
                           "sign in to Mathem privately through the app using OAuth and enable it for this Dot. "
                           "Use the same account in the registered Mathem cloud browser tab.")

    def _quote_selected_ingredients(self, request):
        from dots_mathem_quote import selected_quote

        return selected_quote(self, request)

    def _orders(self, request):
        action = request.get("action")
        if action in {"cancel_confirm", "cancel_reconcile"}:
            confirmation = request.get("confirmation_id")
            if not isinstance(confirmation, str) or not confirmation:
                raise HouseholdError("Use the original Mathem cancellation confirmation_id")
            state = self.store.read()
            protected = state.get("protected_results", {}).get(confirmation, {})
            pending = state.get("pending_cancellation") or {}
            target = None
            if protected.get("kind") == "cancellation":
                target = protected.get("target_id")
            elif pending.get("confirmation_id") == confirmation:
                target = pending.get("order_id")
            if not target or request.get("order_id", target if action == "cancel_reconcile" else None) != target:
                raise HouseholdError("Use the original Mathem cancellation confirmation and order")
            frame = state.get("dots_mathem_live_write") or {}
            if (action == "cancel_reconcile" and pending.get("confirmation_id") == confirmation
                    and frame.get("operation") == "mathem_cancel_submit" and frame_live(frame)):
                return {"cancelled": False, "retry_allowed": False, "confirmation_id": confirmation,
                        "pending_until": frame["expires_at"],
                        "next": "Reconcile this same order cancellation after the original permit expires."}
        result = super()._orders(request)
        if (action == "cancel_reconcile" and result.get("cancelled") is False and not result.get("status")
                and result.get("retry_allowed") is False and result.get("tracking")):
            return {**result, "confirmation_id": confirmation, "order_id": target,
                    "next": "Mathem has not confirmed cancellation. Check this same confirmation again. "
                            "If the deadline is close, ask the owner to check the exact order directly with Mathem, "
                            "then reconcile the original confirmation."}
        return result

    def _checkout_authentication_wait(self, pending, deadline):
        from dots_mathem_checkout import HANDOFF_RETURN

        result = super()._checkout_authentication_wait(pending, deadline)
        if not result:
            return result
        if result["authentication_required"]:
            result["next"] = (
                "Hand over the matching bank challenge privately on the original Mathem tab. "
                f"{HANDOFF_RETURN} Keep BankID and bank credentials out of chat. "
                "Keep the tab open and never submit again."
            )
        result["next"] += (
            " With a fresh command UUID, call checkout.reconcile using the original confirmation_id. "
            "Verify the paid order and matching signed-in receipt before reporting payment. "
            "Record this evidence before a planned cancellation when time permits."
        )
        return result

    def _store_readiness(self, checkout_payment=None):
        result = super()._store_readiness(checkout_payment)
        result["connection"] = self.connection_guidance
        check = result["connection_check"]
        check["scope"] = "Last attached-app selected address check. Delivery availability and payment are checked at checkout."
        if check["status"] == "needs_user_action":
            check["next_action"] = self.connection_guidance
        elif check["status"] != "verified":
            check["next_action"] = "Recheck this Dot's attached Mathem app and selected address."
        verified = self.provider_client.enrollment_verified_at
        result["browser_check"] = {
            "status": "verified" if verified is not None and time.monotonic() - verified < 60 else "unknown",
            "scope": "Signed-in Mathem cloud tab, account and ordinary cart at enrollment only.",
        }
        result["payment_check"]["next_action"] = "Check the saved card in the registered Mathem cloud tab when preparing checkout."
        return result

    def _user_guide(self):
        return {**super()._user_guide(), "store_connection": self.connection_guidance}


def application(state, config, provider):
    from dots_mathem_checkout import DotsMathemBrowser

    browser = DotsMathemBrowser(provider, provider.browser_exchange, tab_id=config["browser_binding"]["tab_id"])
    provider.store = StateStore(state, settings_for(config))
    return MathemApplication(provider.store, provider, browser, products_apply_budget_seconds=COMMAND_SECONDS)


def checked_state(root, config):
    state = dots.existing_root(root / "state")
    dots_session.regular(state / "recipes.sqlite3")
    saved = read_record(state / "state.json", MAX_STATE)
    if saved.get("provider") != "mathem" or saved.get("dots_mathem_binding") != digest(config):
        raise HouseholdError("restore the original Mathem household data and enrollment")
    return state


def prepare_household(home, prepared, config, provider):
    from dots_mathem_planning import seed_planning_state

    with tempfile.TemporaryDirectory(dir=home, prefix=".native-mathem-") as scratch:
        stage = Path(scratch) / "household"
        stage.mkdir(mode=0o700)
        (stage / "calls").mkdir(mode=0o700)
        (stage / "state").mkdir(mode=0o700)
        dots_session.publish_native_record(stage / "config.json", config)
        with file_lock(stage / "command.lock"):
            seed_planning_state(home, stage / "state", settings_for(config))
            app = application(stage / "state", config, provider)
            with app.store.locked() as saved:
                saved["dots_mathem_binding"] = digest(config)
            app.recipes.search(limit=1)
        stage.rename(prepared)
        on_demand._sync_directory(home)


def unused_prepared_state(prepared, config):
    state = checked_state(prepared, config)
    saved = read_record(state / "state.json", MAX_STATE)
    if (any(dots.existing_root(prepared / "calls").iterdir())
            or any(saved.get(k) for k in ("dots_mathem_live_write", "dots_mathem_delivery", "pending_checkout",
                        "pending_cancellation", "cart_plan", "pending_cart_change", "order_change", "cart_change_receipts",
                        "delivery_selection", "managed_product_apply_fence", "protected_results", "protected_requests",
                        "order_snapshots", "order_snapshot_times", "order_snapshot_providers", "occurrences"))):
        raise HouseholdError("restore the original Mathem enrollment with its shopping records")
    return state


def discard_unused_draft(home, prepared):
    # Only the init launcher can address this complete, still unpublished copy.
    # Calls run exclusively in the published root and require its independent anchor.
    config = configuration(read_record(prepared / "config.json"))
    unused_prepared_state(prepared, config)
    if os.path.lexists(home / "native-mathem-enrollment.json") or os.path.lexists(home / "native-mathem"):
        raise HouseholdError("restore the original Mathem enrollment with its shopping records")
    registry = Path(config.get("target_registry", Path.home() / ".meal-concierge-dots-targets"))
    binding = config["browser_binding"]
    with ExitStack() as locks:
        if os.path.lexists(registry):
            dots.existing_root(registry)
            targets = sorted((dots_session.tab_target(binding, binding["tab_id"]), cart_target(config)))
            for target in targets:
                locks.enter_context(file_lock(registry / (target + ".lock")))
            if (any(os.path.lexists(registry / (target + ".json")) for target in targets)
                    or os.path.lexists(library_marker(registry, config))):
                raise HouseholdError("restore the original Mathem claim before changing the enrollment")
        # Remove it from the usable staging name atomically, even if deletion is interrupted.
        with tempfile.TemporaryDirectory(dir=home, prefix=".discarded-mathem-draft-") as scratch:
            prepared.rename(Path(scratch) / "draft")
            on_demand._sync_directory(home)


def publish_prepared(home, root, prepared, state, provider):
    app = application(state, provider.config, provider)
    setup = app.handle({"operation": "setup", "action": "show"})
    prepared.rename(root)
    on_demand._sync_directory(home)
    return {"ok": True, "status": "connected", "provider": "mathem", "currency": "SEK", "setup": setup,
            "next": ("On task-local storage, run native-mathem library-bind before the first native-mathem call, "
                     "including status. Use native-mathem library-call after binding. On retained storage, "
                     "continue in this original household with native-mathem call.")}


def reopen_enrollment(home, root, prepared, requested, reader, emit, locks):
    existing = os.path.lexists(root)
    directory = dots.existing_root(root if existing else prepared)
    on_demand._read_file(directory / "command.lock", 0)
    locks.enter_context(file_lock(directory / "command.lock"))
    original = configuration(read_record(directory / "config.json"))
    owner = dots_session.target_owner(root, original)
    tab = requested["browser_binding"]["tab_id"]
    if (read_record(home / "native-mathem-enrollment.json") != owner
            or requested != dots_session.with_tab(original, tab)):
        raise HouseholdError("reopen the original Mathem household, app and account")
    state = checked_state(directory, original) if existing else unused_prepared_state(directory, original)
    saved = read_record(state / "state.json", MAX_STATE)
    # Only unchanged first enrollment may complete claims interrupted mid-publication.
    # A replacement tab requires the original owned tab and account claims.
    finishing_claims = not existing and requested == original and not saved.get(dots_mathem_rebind.HISTORY)
    registry = dots_session.native_ownership(locks, root, original, new=finishing_claims)
    require_direct_workspace(home)
    if os.path.lexists(library_marker(registry, original)):
        raise HouseholdError(RESTORE_LIBRARY_REGISTRATION)
    active = dots_mathem_rebind.lock_active(locks, original, saved, registry, owner)
    provider = AttachedMathem(active, reader, "init", emit=emit, deadline=time.monotonic() + COMMAND_SECONDS)
    if requested == original or requested == active:
        verify_enrollment(provider)
    elif existing:
        raise HouseholdError("use the original Mathem household's replace_tab operation")
    else:
        store = StateStore(state, settings_for(original))
        dots_mathem_rebind.handle({"operation": "mathem_browser", "action": "replace_tab",
                                   "previous_tab_id": active["browser_binding"]["tab_id"], "tab_id": tab},
                                  original, store, provider, registry, owner)
    if existing:
        return {"ok": True, "status": "connected", "provider": "mathem", "currency": "SEK"}
    return publish_prepared(home, root, prepared, state, provider)


def initialize(home, root, value, reader, emit):
    config = configuration(value, accept_plugin_link=True)
    anchor = home / "native-mathem-enrollment.json"
    prepared = home / ".native-mathem-prepared"
    owner = dots_session.target_owner(root, config)
    with ExitStack() as locks:
        locks.enter_context(file_lock(home / "native-mathem-init.lock"))
        require_direct_workspace(home)
        if os.path.lexists(anchor):
            return reopen_enrollment(home, root, prepared, config, reader, emit, locks)
        if os.path.lexists(root):
            raise HouseholdError("restore the original Mathem household, app and account")
        registry = Path(config.get("target_registry", Path.home() / ".meal-concierge-dots-targets"))
        if os.path.lexists(registry) and os.path.lexists(library_marker(dots.existing_root(registry), config)):
            raise HouseholdError(RESTORE_LIBRARY_REGISTRATION)
        replace_draft = False
        if os.path.lexists(prepared):
            dots.existing_root(prepared)
            original = configuration(read_record(prepared / "config.json"))
            unused_prepared_state(prepared, original)
            replace_draft = original != config
        provider = AttachedMathem(config, reader, "init", emit=emit, deadline=time.monotonic() + COMMAND_SECONDS)
        verify_enrollment(provider)
        if replace_draft:
            discard_unused_draft(home, prepared)
        if not os.path.lexists(prepared):
            prepare_household(home, prepared, config, provider)

        def claim_original():
            binding = config["browser_binding"]
            targets = (dots_session.tab_target(binding, binding["tab_id"]), cart_target(config))
            if any(os.path.lexists(registry / (target + ".json")) for target in targets):
                raise HouseholdError("restore the Mathem journal already enrolled for this account and tab")
            dots_session.publish_native_record(anchor, owner)

        dots_session.native_ownership(locks, root, config, new=True, before_claim=claim_original)
        on_demand._read_file(prepared / "command.lock", 0)
        locks.enter_context(file_lock(prepared / "command.lock"))
        return publish_prepared(home, root, prepared, checked_state(prepared, config), provider)


def validate_request(request):
    if not isinstance(request, dict) or any(key.startswith("_") for key in request):
        raise ValueError("use the public Mathem operations")
    operation, action = request.get("operation"), request.get("action")
    if not isinstance(operation, str) or action is not None and not isinstance(action, str):
        raise ValueError("invalid Mathem operation or action")
    if operation == "checkout" and (request.get("recovery") or request.get("scheduler") or request.get("occurrence")
                                    or action != "reconcile" and request.get("order_id")):
        raise ValueError("use native Mathem checkout for a new ordinary purchase or its original reconciliation")
    if operation == "orders" and action in {"cancel_prepare", "cancel_confirm", "cancel_reconcile"}:
        allowed = {"operation", "action", "order_id", "response_view"}
        if action != "cancel_prepare":
            allowed.add("confirmation_id")
            if not isinstance(request.get("confirmation_id"), str) or not request["confirmation_id"]:
                raise ValueError("Use the original Mathem cancellation confirmation_id")
        if request.keys() - allowed or action != "cancel_reconcile" and not request.get("order_id"):
            raise ValueError("Use the exact Mathem order for this cancellation")
    default = {"cart": "get", "delivery": "list", "orders": "list", "products": "prepare",
               "checkout": "prepare"}.get(operation)
    if operation not in LOCAL_OPERATIONS and (action or default) not in STORE_ACTIONS.get(operation, set()):
        raise ValueError("unsupported native Mathem operation or action")


def same_slot(app, observed, expected):
    return (app._same_delivery_identity(observed, expected) and observed.get("price_ore") == expected.get("price_ore")
            and observed.get("price_kind") == expected.get("price_kind"))


def observed_delivery(app, provider, pending, requested_day):
    from retail_mcp import retail_delivery_slot_date

    original_day = retail_delivery_slot_date(pending["candidate"]["slot_ref"], provider="mathem")
    today = wall_now().astimezone(ZoneInfo("Europe/Stockholm")).date().isoformat()
    if requested_day is not None and (not isinstance(requested_day, str) or date.fromisoformat(requested_day).isoformat() != requested_day):
        raise HouseholdError("use the current Mathem delivery's ISO calendar date")
    # Past delivery windows disappear from the merchant calendar. The ordinary
    # cart can still prove no current reservation, or point to a different one.
    days = dict.fromkeys(day for day in (original_day, requested_day) if day and day >= today)
    selected = []
    for day in days:
        day_slots = provider.call("get_delivery_slots", {"delivery_date": day})
        if day_slots["delivery_date"] != day:
            raise HouseholdError("Mathem delivery response belongs to another date")
        selected.extend(slot for slot in day_slots["slots"] if slot["selected"])
        if day_slots.get("current_selected"):
            selected.append(day_slots["current_selected"])
    cart = provider.call("get_cart", {})
    if "deliverySlot" not in cart:
        raise HouseholdError("Mathem cart omitted its current delivery selection")
    delivery = app._delivery_cart_summary(cart).get("delivery")
    if cart["deliverySlot"] is None:
        if selected:
            raise HouseholdError("Mathem calendar and ordinary cart disagree about the current reservation")
        return cart, None
    if len(selected) != 1 or not app._cart_delivery_matches_slot(delivery, selected[0], provider="mathem"):
        raise HouseholdError("read the cart's current Mathem delivery date and supply current_delivery_date")
    return cart, selected[0]


def settle_delivery(app, provider, pending, request):
    fields = {"operation", "action", "operation_id"}
    accepting = request["action"] == "accept_current"
    if accepting:
        fields.add("current_digest")
    if (not pending or not fields.issubset(request) or set(request) - fields - {"current_delivery_date"}
            or request["operation_id"] != pending["operation_id"]):
        raise HouseholdError("reconcile the original Mathem delivery operation_id")
    cart, slot = observed_delivery(app, provider, pending, request.get("current_delivery_date"))
    target = slot is not None and same_slot(app, slot, pending["candidate"])
    if frame_live(pending):
        return {"reconciled": False, "target_observed": target, "operation_id": pending["operation_id"],
                "retry_allowed": False, "pending_until": pending["expires_at"]}
    current_digest = digest({"original": pending["call_id"], "selected": slot, "cart": cart})
    if accepting and request["current_digest"] != current_digest:
        raise HouseholdError("Mathem delivery changed since its review; read the original selection again")
    if not (accepting or target):
        return {"reconciled": False, "operation_id": pending["operation_id"], "current_selection": slot,
                "current_digest": current_digest, "dispatch_outcome": "unknown", "retry_allowed": False,
                "next": "If the owner accepts the current reservation or its absence, use delivery.accept_current with this digest."}
    if slot is not None:
        app._record_delivery_selection(slot, origin="explicit", candidate_digest=None,
                                       baseline=app.store.read(), cart=cart)
    with app.store.locked() as saved:
        if saved.get("dots_mathem_delivery") != pending:
            raise HouseholdError("the original Mathem delivery guard changed")
        if slot is None:
            saved.pop("delivery_selection", None)
        del saved["dots_mathem_delivery"]
        if (saved.get("dots_mathem_live_write") or {}).get("call_id") == pending["call_id"]:
            del saved["dots_mathem_live_write"]
    return {"reconciled": True, "operation_id": pending["operation_id"], "selected": slot, "target_observed": target,
            "accepted_current": accepting, "dispatch_outcome": "unknown", "retry_allowed": False}


def handle(app, request, provider, identifier):
    state = app.store.read()
    pending = state.get("dots_mathem_delivery")
    op, action = request["operation"], request.get("action")
    cancellation = state.get("pending_cancellation") or {}
    if cancellation.get("status") in {"clicking", "uncertain"}:
        inspection = (op in {"health", "status"} or op == "orders" and action in {None, "list", "get", "cancel_reconcile"}
                      or op == "cart" and action in {None, "get"} or op == "delivery" and action in {None, "list", "options"})
        if not inspection:
            raise HouseholdError("Reconcile the original Mathem cancellation before another operation")
    if op == "delivery" and action == "options" and request.get("address_id") not in (None, provider.config["selected_address_id"]):
        raise HouseholdError("Mathem delivery options require the enrolled delivery address")
    if op == "delivery" and action in {"reconcile", "accept_current"}:
        return settle_delivery(app, provider, pending, request)
    if pending:
        if op in {"health", "status"} or op == "cart" and action in (None, "get") or op == "delivery" and action in (None, "list", "options"):
            return {**app.handle(request), "mathem_delivery_recovery": pending}
        raise HouseholdError("reconcile the pending Mathem delivery request before another operation")
    else:
        if op == "delivery" and action == "select":
            provider.delivery_ref = request.get("slot_ref")
        result = app.handle(request)
        if not provider.delivery_ref or not result.get("selected"):
            return result
        pending = app.store.read().get("dots_mathem_delivery")
        if pending is None:
            return result  # An already-verified selection needed no external write.
        if (pending["operation_id"] != identifier or not same_slot(app, result["selected"], pending["candidate"])):
            raise HouseholdError("Mathem delivery price or window changed; reconcile its original selection")
    with app.store.locked() as saved:
        if (saved.get("dots_mathem_delivery") or {}).get("operation_id") != pending["operation_id"]:
            raise HouseholdError("Mathem delivery guard changed; inspect the original request")
        del saved["dots_mathem_delivery"]
        if (saved.get("dots_mathem_live_write") or {}).get("call_id") == pending["call_id"]:
            del saved["dots_mathem_live_write"]
    return result


def command(home, root, action, value, reader, emit):
    dots.existing_root(root)
    config = configuration(read_record(root / "config.json"))
    if read_record(home / "native-mathem-enrollment.json") != dots_session.target_owner(root, config):
        raise HouseholdError("restore the original Mathem enrollment")
    with ExitStack() as locks:
        on_demand._read_file(root / "command.lock", 0)
        locks.enter_context(file_lock(root / "command.lock"))
        registry = dots_session.native_ownership(locks, root, config, new=False)
        if action == "call":
            require_direct_workspace(home)
            if os.path.lexists(library_marker(registry, config)):
                raise HouseholdError(RESTORE_LIBRARY_REGISTRATION)
        return command_body(root, config, action, value, reader, emit, registry, dots_session.target_owner(root, config))


def command_body(root, config, action, value, reader, emit, registry, owner, *, from_library=False):
    required = {"request_id"} if action == "receipt" else {"request_id", "request"}
    dots.object_fields(value, required, required)
    identifier = value["request_id"]
    if not isinstance(identifier, str) or str(uuid.UUID(identifier)) != identifier:
        raise ValueError("use a canonical Mathem command UUID")
    if action == "call":
        validate_request(value["request"])
    dots.existing_root(root)
    calls = dots.existing_root(root / "calls")
    state = checked_state(root, config)
    intent, receipt = calls / (identifier + ".json"), calls / (identifier + ".receipt.json")
    if os.path.lexists(intent):
        original = read_record(intent)
        if original.get("binding") != digest(config) or (
                action == "call" and original.get("request_sha256") != digest(value["request"])):
            raise HouseholdError("Mathem command ID already belongs to another operation")
        if os.path.lexists(receipt):
            return {**read_record(receipt), "historical": True}
        return {"ok": False, "status": "incomplete", "request_id": identifier,
                "next": "Read the original cart, delivery or checkout guard and reconcile before any new write."}
    if action == "receipt":
        return {"ok": False, "status": "not_found", "request_id": identifier}
    request = value["request"]
    dots_session.publish_native_record(intent, {"request_sha256": digest(request), "binding": digest(config)})
    try:
        with ExitStack() as locks:
            saved = read_record(state / "state.json", MAX_STATE)
            active = dots_mathem_rebind.lock_active(locks, config, saved, registry, owner, from_library=from_library)
            provider = AttachedMathem(active, reader, identifier, emit=emit, deadline=time.monotonic() + COMMAND_SECONDS)
            if request["operation"] == "mathem_browser":
                store = StateStore(state, settings_for(config))
                result = dots_mathem_rebind.handle(request, config, store, provider, registry, owner)
            else:
                app = application(state, active, provider)
                result = handle(app, request, provider, identifier)
        ending = {"ok": True, "request_id": identifier, "result": result}
    except (HouseholdError, ValueError, OSError) as error:
        ending = {"ok": False, "request_id": identifier, "error": str(error)}
    dots_session.publish_native_record(receipt, ending, MAX_LINE)
    return ending


def run(home, action, reader, *, emit=dots_session.emit):
    home = dots.existing_root(home)
    if action not in ACTIONS:
        raise ValueError("unsupported installed Mathem command")
    value = reader.line(time.monotonic() + 60)
    root = home / "native-mathem"
    if action == "init":
        return initialize(home, root, value, reader, emit)
    return command(home, root, action, value, reader, emit)


def execute(home, action):
    with dots_session.input_mode():
        value = run(home, action, dots_session.Input(maximum=MAX_LINE))
    return value, 0 if value["ok"] else 1

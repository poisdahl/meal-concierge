"""Accept an independently read empty cart after one expired, unacknowledged native add."""
from datetime import datetime, timezone
import os
import re

from clients import dots, dots_meny_library as library
from core import HouseholdError
from menu_planning import digest
from meny import normalize_product_ref
from on_demand import MAX_HOUSEHOLD_STATE, _json, _read_file


ORIGINAL_ERROR = "native host reply deadline reached; never repeat an uncertain write"
OWNER_TERMS = {"accept_unknown_dispatch", "original_executor_retired", "no_pending_clicks", "sole_cart_custody"}
EVIDENCE_KEYS = {"original_request_id", "operation_id", "call_id", "batch_sha256", "intent_sha256", "result_sha256",
                 "original_publication"}
EMPTY = digest({})


def validate_request(request):
    fields = OWNER_TERMS | {"operation", "action", "original_request_id", "operation_id", "cart_digest"}
    dots.object_fields(request, fields, fields)
    if (request["operation"] != "cart" or request["action"] != "accept_current"
            or any(request[key] is not True for key in OWNER_TERMS) or request["cart_digest"] != EMPTY
            or not isinstance(request["original_request_id"], str) or not library.UUID.fullmatch(request["original_request_id"])
            or not isinstance(request["operation_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", request["operation_id"])):
        raise ValueError("accept only the exact empty cart with sole custody, a stopped executor and no pending clicks")


def singleton_product(pending, operation_id):
    from clients import dots_session as native
    if (not native.valid_ordinary_cart_batch(pending) or not pending.get("cart_only") or pending["before"]
            or pending["operation_id"] != operation_id or len(pending["operations"]) != 1):
        raise HouseholdError("the original pending cart is not one standalone unit added to an empty cart")
    operation = pending["operations"][0]
    product = operation["productId"]
    if operation["quantity"] != 1 or pending["expected"] != {product: 1}:
        raise HouseholdError("the original pending add must be exactly one unit of its original product")
    return product


def bound_checkpoint(root, config, state, record):
    from clients import dots_session as native
    protected = library.STATE_KEYS - {"pending_cart_change", "native_cart_writes_enabled",
                                      "native_config_sha256", "native_cart_dispatch_protocol"}
    marker = _json(_read_file(root / library.MARKER, 4096))
    config_bytes = _read_file(root / "config.json", native.MAX_LINE)
    config_sha = dots.digest(config_bytes)
    owner = dots.digest(dots.encoded([str(root), config_sha]))
    checkpoint = library.open_snapshot(record["checkpoint"])
    local = _read_file(root / "state" / "state.json", MAX_HOUSEHOLD_STATE)
    if (any(marker.get(k) != record.get(k) for k in ("format", "file", "registration", "owner"))
            or record.get("owner") != owner or record.get("phase") not in {"ready", "command"}
            or not config.get("browser_binding") or native.configuration(_json(config_bytes)) != config
            or checkpoint["config_sha256"] != config_sha or state.get("native_config_sha256") != config_sha
            or checkpoint["state_sha256"] != dots.digest(local) or dots.encoded(_json(local)) != dots.encoded(state)
            or native.cart_writes_enabled(config, state) or record.get("spent") != {}
            or record.get("verified_order") or record.get("linked_orders") or any(state.get(k) for k in protected)
            or any(state.get(k) for k in ("protected_requests", "protected_results", "native_meny_unknown_receipts",
                                          "managed_product_apply_fence", "native_cart_legacy_reset", native.TAB_REBIND, native.TAB_HISTORY))
            or checkpoint["transactions"] != {k: state[k] for k in library.STATE_KEYS if k in state}):
        raise HouseholdError("restore the original registered household with writes disabled and no other transaction")
    return checkpoint


def witnessed_frame(root, config_sha, pending, record, checkpoint, original_request_id):
    from clients import dots_session as native
    attempt, frame = native.cart_dispatch_frame(root / "state", config_sha, pending)
    private_frame = checkpoint["cart_dispatch"].get(attempt.name)
    if (not frame or frame["command_id"] != original_request_id or dots.timestamp(frame["expires_at"]) >= datetime.now(timezone.utc)
            or private_frame != {"frame.json": frame} or os.path.lexists(attempt / "ack.json")
            or sum(item.get("frame.json", {}).get("command_id") == original_request_id
                   for item in checkpoint["cart_dispatch"].values()) != 1):
        raise HouseholdError("the original expired singleton frame or its unacknowledged ending changed")
    permit = record.get("permit")
    if permit is not None and (permit.get("effect") != "cart_write" or permit.get("operation") != "manipulate_cart"
                               or any(permit.get(k) != frame[k] for k in ("command_id", "call_id", "expires_at"))):
        raise HouseholdError("another private permit prevents accepting the empty cart")
    return attempt, frame


def original_singleton(root, config, state, record, original_request_id, operation_id):
    """Validate the original receipt and private checkpoint without changing either of them."""
    from clients import dots_session as native
    if not isinstance(original_request_id, str) or not library.UUID.fullmatch(original_request_id):
        raise ValueError("use the exact original cart command UUID")
    checkpoint = bound_checkpoint(root, config, state, record)
    pending = state.get("pending_cart_change")
    product = singleton_product(pending, operation_id)
    config_sha = state["native_config_sha256"]
    if operation_id in (state.get("cart_change_receipts") or {}):
        raise HouseholdError("the original cart operation already has an ending")
    attempt, frame = witnessed_frame(root, config_sha, pending, record, checkpoint, original_request_id)
    command = dots.existing_root(root / "calls" / original_request_id)
    intent = _read_file(command / "intent.json", native.MAX_LINE)
    ending = _read_file(command / "result.json", 8 * 1024 * 1024)
    private = checkpoint["calls"].get(original_request_id, {})
    if (original_request_id in record.get("pre_registration_requests", [])
            or private.get("intent_sha256") != dots.digest(intent) or private.get("result_sha256") != dots.digest(ending)
            or private.get("ok") is not False or (private.get("operation"), private.get("action")) != ("cart", "ensure")):
        raise HouseholdError("the original failed cart command does not match its private receipt")
    envelope = _json(intent)
    original = envelope["input"]["request"]
    payload = {k: v for k, v in original.items() if k not in native.CART_PROJECTION_FIELDS}
    items = payload.get("requirements")
    if (envelope["input"]["request_id"] != original_request_id or envelope["config_sha256"] != config_sha
            or set(payload) != {"operation", "action", "cart_only", "requirements"}
            or (payload["operation"], payload["action"]) != ("cart", "ensure") or payload["cart_only"] is not True
            or digest(payload) != pending["request_digest"] or not isinstance(items, list) or len(items) != 1
            or not isinstance(items[0], dict) or set(items[0]) != {"product_id", "product_name", "quantity"}
            or type(items[0]["quantity"]) is not int or items[0]["quantity"] != 1
            or not isinstance(items[0]["product_name"], str) or not items[0]["product_name"].strip()
            or normalize_product_ref(items[0]["product_id"]) != product):
        raise HouseholdError("the original command did not request this exact one-unit cart-only add")
    outcome = _json(ending)
    seal = outcome.pop("native_library_ending", None)
    if (outcome != {"ok": False, "error": ORIGINAL_ERROR} or not isinstance(seal, dict)
            or set(seal) != {"request_id", "registration", "publication", "snapshot", "result_sha256"}
            or seal["request_id"] != original_request_id or seal["registration"] != record["registration"]
            or seal["result_sha256"] != dots.digest(dots.encoded(outcome))
            or any(not isinstance(seal[key], str) or not library.HEX.fullmatch(seal[key]) for key in ("publication", "snapshot"))):
        raise HouseholdError("the original native deadline failure is missing its private command seal")
    return {"original_request_id": original_request_id, "operation_id": operation_id, "call_id": frame["call_id"],
            "batch_sha256": attempt.name, "intent_sha256": private["intent_sha256"], "result_sha256": private["result_sha256"],
            "original_publication": seal["publication"]}


def archived_singleton(state, evidence):
    """Return the immutable first owner review only when its complete native archive matches."""
    from clients import dots_session as native
    if not isinstance(evidence, dict) or set(evidence) != EVIDENCE_KEYS or state.get("pending_cart_change"):
        return None
    receipt = (state.get("cart_change_receipts") or {}).get(evidence["operation_id"]) or {}
    if not isinstance(receipt, dict) or not isinstance(receipt.get("native_owner_review"), dict):
        return None
    review = receipt.get("native_owner_review") or {}
    pending = receipt.get("original_operation")
    if (set(receipt) != {"status", "dispatch_outcome", "original_operation", "observed_digest", "native_owner_review"}
            or set(review) != EVIDENCE_KEYS | {"kind", "observed_at", "cart_digest", *OWNER_TERMS}
            or review["kind"] != "single_add_empty_baseline" or review["cart_digest"] != EMPTY
            or any(review[key] is not True for key in OWNER_TERMS) or any(review[k] != v for k, v in evidence.items())
            or receipt.get("status") != "owner_accepted_cart" or receipt.get("dispatch_outcome") != "unknown"
            or receipt.get("observed_digest") != EMPTY or not isinstance(pending, dict)
            or native.cart_dispatch_digest(state["native_config_sha256"], pending) != evidence["batch_sha256"]):
        return None
    try:
        singleton_product(pending, evidence["operation_id"])
        dots.timestamp(review["observed_at"])
    except (HouseholdError, ValueError, TypeError):
        return None
    return review


def accept(root, app, config, reader, request):
    from clients import dots_session as native
    validate_request(request)
    journal = getattr(reader, "journal", None)
    if journal is None:
        raise HouseholdError("the original private MENY registration is required for this cart acceptance")
    record = journal.record
    original, operation = request["original_request_id"], request["operation_id"]
    gate = (record.get("program_transfer") or {}).get("cart_recovery")
    saved = app.store.read()
    pending = saved.get("pending_cart_change")
    if pending:
        evidence = original_singleton(root, config, saved, record, original, operation)
        if gate is not None and gate != evidence:
            raise HouseholdError("the pending singleton differs from the restricted recovery transfer")
        attempt, frame = native.cart_dispatch_frame(root / "state", saved["native_config_sha256"], pending)
    else:
        checkpoint = bound_checkpoint(root, config, saved, record)
        if (not gate or "cart_recovery_ending" in record or gate["original_request_id"] != original or gate["operation_id"] != operation
                or archived_singleton(saved, gate) is None):
            raise HouseholdError("the original pending singleton or its restricted acceptance is missing")
        evidence = gate
        pending = saved["cart_change_receipts"][operation]["original_operation"]
        attempt, frame = witnessed_frame(root, saved["native_config_sha256"], pending, record, checkpoint, original)
    binding = config["browser_binding"]
    read = native.verify_observation(reader, binding, binding["tab_id"], command_id=app.provider_client.command_id)
    cart, observed = native.read_observation_cart(read)
    if (cart["count"] or cart["total"] or cart["items"] or cart["delivery"] is not None
            or not frame or dots.timestamp(observed) < dots.timestamp(frame["expires_at"])):
        raise HouseholdError("owner acceptance requires a freshly verified empty ordinary cart without a delivery slot")
    with app.store.locked() as state:
        if (saved != state or native.cart_dispatch_frame(root / "state", state["native_config_sha256"], pending) != (attempt, frame)
                or os.path.lexists(attempt / "ack.json")):
            raise HouseholdError("the original cart household changed during the owner review")
        if state.get("pending_cart_change"):
            if original_singleton(root, config, state, record, original, operation) != evidence:
                raise HouseholdError("the original singleton evidence changed during the owner review")
            app.allow_observed_cart_recovery = True
            app._archive_observed_cart_target(state, state["pending_cart_change"], {}, owner_accepted=True)
            state["cart_change_receipts"][operation]["native_owner_review"] = {
                **evidence, "kind": "single_add_empty_baseline", "cart_digest": EMPTY, "observed_at": observed,
                **{key: True for key in OWNER_TERMS}}
        elif archived_singleton(state, evidence) is None:
            raise HouseholdError("the original owner acceptance changed during fresh readback")
    return {"status": "owner_accepted_cart", "historical_dispatch": "unknown", "cart_write_pending": False,
            "writes_enabled": False, "readback": "empty_unreserved_ordinary_cart", "observed_at": observed,
            "observation_scope": "fresh", "dispatch": False, **native.RENDERED_UI_EVIDENCE}

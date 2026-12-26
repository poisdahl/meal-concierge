"""Witness a single replacement checkout after the original merchant positively stopped before its click."""
from datetime import datetime, timedelta, timezone
import json

from clients import dots, dots_meny_checkout as checkout, dots_meny_delivery as delivery, dots_meny_library as library
from clients import dots_meny_cancellation as cancellation, dots_meny_edit as edit, dots_meny_payment as payment
from on_demand import MAX_HOUSEHOLD_STATE, _json, _read_file


STAGE = "checkout_merchant_submission"
IDS = {"original_request_id", "checkout_id", "merchant_call_id"}
DIGESTS = {"intent_sha256", "result_sha256", "seal_sha256", "binding_sha256", "cart_sha256", "history_sha256", "quote_sha256"}
PERMIT_FIELDS = {"operation", "effect", "command_id", "call_id", "expires_at"}


def identifiers(value):
    if not all(isinstance(value.get(k), str) and library.UUID.fullmatch(value[k]) for k in IDS):
        raise ValueError("use the original stopped MENY command, checkout and merchant call UUIDs")


def retry_input(value):
    fields = IDS | {"original_executor_stopped"}
    dots.object_fields(value, fields, fields)
    identifiers(value)
    if value["original_executor_stopped"] is not True:
        raise ValueError("the original stopped MENY checkout executor must have ended")
    return {key: value[key] for key in IDS}


def original_stage(proof):
    return {"request_id": proof["original_request_id"], "call_id": proof["merchant_call_id"]}


def validate_original(proof, record, checkpoint):
    """Check the immutable proof against the original private command, including after a new checkout."""
    fields = IDS | DIGESTS | {"permit"}
    dots.object_fields(proof, fields, fields)
    identifiers(proof)
    permit = proof["permit"]
    dots.object_fields(permit, PERMIT_FIELDS | {"frame_sha256"}, PERMIT_FIELDS | {"frame_sha256"})
    original = checkpoint["calls"].get(proof["original_request_id"], {})
    evidence = original.get("evidence", {})
    if (any(not isinstance(proof[k], str) or not library.HEX.fullmatch(proof[k]) for k in DIGESTS)
            or not library.HEX.fullmatch(str(permit["frame_sha256"]))
            or (permit["operation"], permit["effect"]) != ("submit_meny_checkout", "merchant_submission")
            or (permit["command_id"], permit["call_id"]) != (proof["original_request_id"], proof["merchant_call_id"])
            or (original.get("operation"), original.get("action")) != ("checkout", "submit_native") or original.get("ok") is not True
            or any(original.get(k) != proof[k] for k in ("intent_sha256", "result_sha256"))
            or proof["original_request_id"] in record.get("pre_registration_requests", [])
            or evidence.get("recorded_status") != "checkout_not_submitted"
            or evidence.get("merchant_dispatch") != {"status": "stopped_before_click", "reviewed_control": payment.CHECKOUT_CONTROL}
            or evidence.get("vipps_dispatch") != {"status": "no_permit_recorded"}
            or evidence.get("vipps_request_observed") is not False):
        raise ValueError("the private MENY receipt does not prove the original merchant stopped before its first click")
    dots.timestamp(permit["expires_at"])
    stopped = checkpoint["transactions"].get(checkout.STATE_KEY) or {}
    if stopped.get("checkout_id") == proof["checkout_id"]:
        merchant = stopped.get("merchant") or {}
        if (stopped.get("status") != "checkout_not_submitted" or merchant.get("ending") != "not_dispatched"
                or (merchant.get("command_id"), merchant.get("call_id")) != (permit["command_id"], permit["call_id"])
                or delivery.digest({**stopped["account"], "tab_id": stopped["tab"]}) != proof["binding_sha256"]
                or merchant.get("original_cart_sha256") != proof["cart_sha256"]
                or delivery.digest(merchant.get("before_orders")) != proof["history_sha256"]
                or delivery.digest(stopped.get("quote")) != proof["quote_sha256"]):
            raise ValueError("the private checkout retry baseline differs from its recorded original stop")


def require_clear(state, record):
    if (set(record["spent"]) != {STAGE} or record.get("verified_order") or record.get("linked_orders")
            or any(state.get(k) for k in delivery.ORDINARY | {edit.STATE_KEY, cancellation.FRAME_KEY,
                       "managed_product_apply_fence", payment.UNKNOWN_RECEIPTS})
            or (state.get(delivery.STATE_KEY) or {}).get("status") in delivery.PENDING):
        raise ValueError("a payment, order, edit or unresolved store change prevents a replacement MENY checkout")


def original_stop(root, config, state, record, original_request_id, checkout_id, merchant_call_id):
    """Prove the original exact registered checkout stop under the original local and private locks."""
    from clients.dots_session import PRE_CLICK_STOP
    proof = {"original_request_id": original_request_id, "checkout_id": checkout_id, "merchant_call_id": merchant_call_id}
    identifiers(proof)
    current = library.snapshot(root)
    marker = _json(_read_file(root / library.MARKER, 4096))
    config_data = _read_file(root / "config.json", 65536)
    state_data = _read_file(root / "state" / "state.json", MAX_HOUSEHOLD_STATE)
    checkpoint = library.open_snapshot(record["checkpoint"])
    if (record["phase"] != "ready" or record.get("checkout_retry") or current["sha256"] != record["checkpoint"]["sha256"]
            or any(marker.get(k) != record.get(k) for k in ("format", "file", "registration", "owner"))
            or record["owner"] != delivery.digest([str(root), dots.digest(config_data)])
            or state != _json(state_data) or config != _json(config_data)
            or checkpoint["state_sha256"] != dots.digest(state_data) or checkpoint["config_sha256"] != dots.digest(config_data)
            or record["spent"].get(STAGE) != original_stage(proof)):
        raise ValueError("restore the exact ready private MENY journal and its original checkout household")
    require_clear(state, record)
    binding = config["browser_binding"]
    stopped = state.get(checkout.STATE_KEY) or {}
    merchant = stopped.get("merchant") or {}
    keys = {"status", "checkout_id", "account", "tab", "quote", "expires_at", "hold_expires_at", "review_digest", "merchant"}
    merchant_keys = {"command_id", "call_id", "emitted_at", "expires_at", "reviewed_control", "before_orders",
                     "original_cart_sha256", "ending", "observed_at"}
    if (set(stopped) != keys or set(merchant) != merchant_keys or stopped["status"] != "checkout_not_submitted"
            or stopped["checkout_id"] != checkout_id or stopped["tab"] != binding["tab_id"]
            or stopped["account"] != {k: v for k, v in binding.items() if k != "tab_id"}
            or stopped["review_digest"] != delivery.digest({k: stopped[k] for k in ("checkout_id", "quote", "account", "tab")})
            or merchant["ending"] != "not_dispatched" or merchant["reviewed_control"] != payment.CHECKOUT_CONTROL
            or (merchant["command_id"], merchant["call_id"]) != (original_request_id, merchant_call_id)):
        raise ValueError("verify the terminal original checkout, original binding and positive stop before the first click")
    emitted, observed, expires = (dots.timestamp(merchant[k]) for k in ("emitted_at", "observed_at", "expires_at"))
    if not emitted <= observed < expires <= emitted + timedelta(seconds=45):
        raise ValueError("the original MENY merchant stop was outside its issued permit")
    args = {"url": checkout.CHECKOUT_URL, "control": merchant["reviewed_control"], "checkout_id": checkout_id,
            "review_digest": stopped["review_digest"], "quote": stopped["quote"], "before_orders": merchant["before_orders"],
            "original_cart_sha256": merchant["original_cart_sha256"]}
    frame = {"kind": "native_host_request", "provider": "meny", "operation": "submit_meny_checkout",
             "arguments": args, "browser_binding": binding, "effect": "merchant_submission", "stop_before_first_click_result": PRE_CLICK_STOP,
             **{k: merchant[k] for k in ("call_id", "command_id", "emitted_at", "expires_at")}}
    permit = {**{k: frame[k] for k in PERMIT_FIELDS}, "frame_sha256": delivery.digest(frame)}
    if record["request_id"] == original_request_id and record["permit"] != permit:
        raise ValueError("the private merchant permit differs from the original stopped MENY frame")
    command = dots.existing_root(root / "calls" / original_request_id)
    intent = _read_file(command / "intent.json", 65536)
    ending = _read_file(command / "result.json", 8 * 1024 * 1024)
    output = _json(ending)
    seal = output.pop("native_library_ending", {})
    request = {"operation": "checkout", "action": "submit_native", "checkout_id": checkout_id,
               "review_digest": stopped["review_digest"], "approved_reservation_ore": stopped["quote"]["reservation_ore"]}
    check = stopped["quote"].get("dietary_check")
    if check and check["review_product_ids"]:
        request["dietary_review_digest"] = check["assessment_digest"]
    if (_json(intent) != {"input": {"request_id": original_request_id, "request": request}, "config_sha256": dots.digest(config_data)}
            or output != {"ok": True, "result": checkout.view(stopped)}
            or set(seal) != {"registration", "publication", "request_id", "result_sha256", "snapshot"}
            or seal["registration"] != record["registration"] or seal["request_id"] != original_request_id
            or seal["result_sha256"] != delivery.digest(output)
            or not all(library.HEX.fullmatch(str(seal[k])) for k in ("snapshot", "publication"))
            or record["request_id"] == original_request_id and seal["snapshot"] != library.snapshot(root, omit_ending=original_request_id)["sha256"]):
        raise ValueError("the exact original sealed MENY command ending is required for a replacement checkout")
    proof.update(permit=permit, intent_sha256=dots.digest(intent), result_sha256=dots.digest(ending),
                 seal_sha256=delivery.digest(seal), binding_sha256=delivery.digest(binding), cart_sha256=merchant["original_cart_sha256"],
                 quote_sha256=delivery.digest(stopped["quote"]), history_sha256=delivery.digest(merchant["before_orders"]))
    validate_original(proof, record, checkpoint)
    return proof


def prepare(root, record, command, value):
    ids = retry_input(value)
    if command["request"] != {"operation": "checkout", "action": "prepare_native"} or command["request_id"] in ids.values():
        raise ValueError("request a new native MENY checkout review for the single stopped merchant stage")
    config = _json(_read_file(root / "config.json", 65536))
    state = _json(_read_file(root / "state" / "state.json", MAX_HOUSEHOLD_STATE))
    require_clear(state, record)
    existing = record.get("checkout_retry")
    source_review = {}
    if existing:
        proof = existing["original"]
        current = state.get(checkout.STATE_KEY) or {}
        safe_review = current.get("status") == "checkout_not_submitted" and current.get("checkout_id") == proof["checkout_id"]
        identifier = current.get("checkout_id")
        if current.get("status") == "checkout_review" and identifier:
            if identifier == existing.get("incomplete_review"):
                source_review = {"incomplete_review": identifier}
                safe_review = True
            elif (identifier in (existing["checkout_id"], existing.get("previous_review"))
                  and completed_review(library.open_snapshot(record["checkpoint"]), identifier)):
                source_review = {"previous_review": identifier}
                safe_review = True
        if not safe_review or any(proof[k] != v for k, v in ids.items()) or not available(record):
            raise ValueError("the replacement MENY merchant stage was already issued or belongs to another checkout")
    else:
        proof = original_stop(root, config, state, record, **ids)
    transferred = record.get("program_transfer", {}).get("checkout_retry")
    if transferred is not None and proof != transferred:
        raise ValueError("the original stopped checkout differs from its verified program transfer")
    return {"original": proof, "checkout_id": command["request_id"], **source_review}


def available(record):
    retry = record.get("checkout_retry")
    return bool(retry and "replacement" not in retry and record["spent"].get(STAGE) == original_stage(retry["original"]))


def completed_review(checkpoint, checkout_id):
    entry = checkpoint["calls"].get(checkout_id, {})
    return (entry.get("ok") is True and (entry.get("operation"), entry.get("action")) == ("checkout", "prepare_native")
            and entry.get("evidence", {}).get("recorded_status") == "checkout_review")


def incomplete_review(entry, config_sha256, identifier):
    intent = {"config_sha256": config_sha256, "input": {
        "request_id": identifier, "request": {"operation": "checkout", "action": "prepare_native"}}}
    return entry == {"operation": "checkout", "action": "prepare_native", "intent_sha256": delivery.digest(intent)}


def review_witness(record, review):
    return {"request_id": record["request_id"], "publication": record["publication"], "review_sha256": delivery.digest(review)}


def interrupted_review(root, native, record, request, previous, current):
    """Retire solely the local review written by this stopped read-only prepare, without granting a permit."""
    target = record["request_id"]
    if (request != {"operation": "checkout", "action": "prepare_native"} or not available(record)
            or target != record["checkout_retry"]["checkout_id"] or record["permit"] is not None):
        return False
    config = _read_file(root / "config.json", native.MAX_LINE)
    _, state, active = native.load_bound_state(root, config, native.configuration(_json(config)))
    require_clear(state, record)
    proof = record["checkout_retry"]["original"]
    review = current["transactions"].get(checkout.STATE_KEY) or {}
    binding = active["browser_binding"]
    fields = {"status", "checkout_id", "account", "tab", "quote", "review_digest", "expires_at", "hold_expires_at"}
    if (set(review) != fields or review["status"] != "checkout_review" or review["checkout_id"] != target
            or delivery.digest(binding) != proof["binding_sha256"] or review["tab"] != binding["tab_id"]
            or review["account"] != {k: v for k, v in binding.items() if k != "tab_id"}
            or delivery.digest(review["quote"]) != proof["quote_sha256"]
            or review["review_digest"] != delivery.digest({k: review[k] for k in ("checkout_id", "quote", "account", "tab")})):
        return False
    try:
        written = _json(_read_file(root / "calls" / target / "checkout-review.json", 4096))
    except FileNotFoundError:
        return False
    if written != review_witness(record, review):
        return False
    expires = dots.timestamp(review["expires_at"])
    if expires > min(dots.timestamp(review["hold_expires_at"]), datetime.now(timezone.utc) + timedelta(minutes=5)):
        return False
    # The only permissible local change is this replacement checkout. Check every byte
    # of the old state, including fields that the private transaction summary omits.
    for checkpoint in (current, previous):
        state[checkout.STATE_KEY] = checkpoint["transactions"][checkout.STATE_KEY]
        data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        if dots.digest(data) != checkpoint["state_sha256"]:
            return False
    return True


def admits_submit(record, request):
    return (available(record) and request.get("checkout_id") == record["checkout_retry"]["checkout_id"]
            and completed_review(library.open_snapshot(record["checkpoint"]), request["checkout_id"]))


def check_review(record, checkout_id, quote, binding):
    retry = record.get("checkout_retry")
    if retry is None:
        return
    proof = retry["original"]
    if (not available(record) or checkout_id != retry["checkout_id"] or delivery.digest(binding) != proof["binding_sha256"]
            or delivery.digest(quote) != proof["quote_sha256"]):
        raise ValueError("the replacement checkout requires the original account, tab, cart, order history, delivery and exact quote")


def check(record, checkout_id, quote, orders, cart_sha256, binding):
    check_review(record, checkout_id, quote, binding)
    retry = record.get("checkout_retry")
    if retry and (delivery.digest(orders) != retry["original"]["history_sha256"] or cart_sha256 != retry["original"]["cart_sha256"]):
        raise ValueError("the replacement checkout requires the original ordinary cart and complete order history")


def validate_retry(record, checkpoint):
    retry = record["checkout_retry"]
    dots.object_fields(retry, {"original", "checkout_id", "replacement", "previous_review", "incomplete_review"}, {"original", "checkout_id"})
    proof = retry["original"]
    validate_original(proof, record, checkpoint)
    target = retry["checkout_id"]
    if "previous_review" in retry:
        previous = retry["previous_review"]
        if (not library.UUID.fullmatch(str(previous)) or previous == target or previous in (proof[k] for k in IDS)
                or not completed_review(checkpoint, previous)):
            raise ValueError("the previous replacement checkout review has no original positive receipt")
    if "incomplete_review" in retry:
        identifier = retry["incomplete_review"]
        if (not library.UUID.fullmatch(str(identifier)) or identifier in (proof[k] for k in IDS)
                or not incomplete_review(checkpoint["calls"].get(identifier), checkpoint["config_sha256"], identifier)):
            raise ValueError("the interrupted checkout review must retain its original intent without an ending")
    if (not library.UUID.fullmatch(str(target)) or target in (proof[k] for k in IDS)
            or "replacement" in retry and retry["replacement"] == original_stage(proof)
            or record["spent"].get(STAGE) != retry.get("replacement", original_stage(proof))
            or record.get("program_transfer", {}).get("checkout_retry", proof) != proof):
        raise ValueError("the replacement MENY checkout differs from the original single stopped stage")

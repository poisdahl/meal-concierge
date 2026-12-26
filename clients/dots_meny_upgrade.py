"""Select an installed build for the original private MENY registration."""
from contextlib import ExitStack
import json
import re
import time

from clients import dots, dots_meny_checkout_retry as checkout_retry, dots_meny_library as journal, dots_session as native
import hosted_oda_library as library
import install
from on_demand import MAX_HOUSEHOLD_STATE, _json, _read_file
from runtime_ownership import file_lock


COMMIT = re.compile(r"[0-9a-f]{40}")
RELEASE = re.compile(r"release-[0-9a-f]{32}")
OPERATION_ID = re.compile(r"[0-9a-f]{32}")


def validate_transfer(record, checkpoint):
    transfer = record["program_transfer"]
    keys = {"from_build", "from_release", "to_release", "past_commits", "receipt_commits"}
    dots.object_fields(transfer, keys | {"cart_recovery", "checkout_retry", "checkout_continuation"}, keys)
    previous = library.build_identity({**transfer["from_build"], "source_modified": False})
    past = transfer["past_commits"]
    receipts = transfer["receipt_commits"]
    if (previous != transfer["from_build"] or not isinstance(past, list) or not past
            or any(not isinstance(v, str) or not COMMIT.fullmatch(v) for v in past)
            or len(set(past)) != len(past) or past[-1] != previous["source_commit"]
            or record["build"]["source_commit"] in past
            or any(not isinstance(transfer[key], str) or not RELEASE.fullmatch(transfer[key])
                   for key in ("from_release", "to_release")) or transfer["from_release"] == transfer["to_release"]
            or not isinstance(receipts, dict) or len(receipts) > journal.MAX_COMMANDS
            or any(not journal.UUID.fullmatch(identifier) or (commit is not None and commit not in past)
                   for identifier, commit in receipts.items())):
        raise ValueError("the original private MENY program transfer could not be verified")
    if "checkout_retry" in transfer:
        stop = transfer["checkout_retry"]
        checkout_retry.validate_original(stop, record, checkpoint)
        if any(receipts.get(stop[key]) != previous["source_commit"] for key in ("original_request_id", "checkout_id")):
            raise ValueError("the private stopped MENY checkout was not issued by the transferred build")
    if "checkout_continuation" in transfer:
        validate_continuation(record, checkpoint)
    if "cart_recovery" in transfer:
        proof = transfer["cart_recovery"]
        cart_issuer = previous["source_commit"]
        if "checkout_retry" in transfer:
            # The preceding transfer already verified and retired this earlier cart add.
            if len(past) < 2 or "cart_recovery_ending" not in record:
                raise ValueError("restore the prior completed MENY cart recovery before a checkout transfer")
            cart_issuer = past[-2]
        fields = {"original_request_id", "operation_id", "call_id", "batch_sha256", "intent_sha256",
                  "result_sha256", "original_publication"}
        dots.object_fields(proof, fields, fields)
        if (not journal.UUID.fullmatch(str(proof["original_request_id"])) or not OPERATION_ID.fullmatch(str(proof["operation_id"]))
                or not journal.UUID.fullmatch(str(proof["call_id"])) or any(not journal.HEX.fullmatch(str(proof[k]))
                    for k in ("batch_sha256", "intent_sha256", "result_sha256", "original_publication"))
                or receipts.get(proof["original_request_id"]) != cart_issuer):
            raise ValueError("the recovery transfer does not identify one original registered MENY cart addition")
        original = checkpoint["calls"].get(proof["original_request_id"], {})
        attempt = checkpoint["cart_dispatch"].get(proof["batch_sha256"], {})
        frame = attempt.get("frame.json", {})
        if (original.get("ok") is not False or (original.get("operation"), original.get("action")) != ("cart", "ensure")
                or any(original.get(k) != proof[k] for k in ("intent_sha256", "result_sha256"))
                or set(attempt) != {"frame.json"} or frame.get("command_id") != proof["original_request_id"]
                or frame.get("call_id") != proof["call_id"] or frame.get("batch_sha256") != proof["batch_sha256"]):
            raise ValueError("the original MENY cart command or frame differs from its recovery transfer")
    if "cart_recovery_ending" in record:
        ending = record["cart_recovery_ending"]
        dots.object_fields(ending, {"request_id", "result_sha256"}, {"request_id", "result_sha256"})
        if "cart_recovery" not in transfer or not journal.UUID.fullmatch(str(ending["request_id"])):
            raise ValueError("the private MENY cart recovery ending has no original transfer")
        entry = checkpoint["calls"].get(ending["request_id"], {})
        intent = {"input": {"request_id": ending["request_id"], "request": acceptance(transfer["cart_recovery"])},
                  "config_sha256": checkpoint["config_sha256"]}
        if (entry.get("ok") is not True or entry.get("operation") != "cart" or entry.get("action") != "accept_current"
                or entry.get("intent_sha256") != dots.digest(dots.encoded(intent)) or not journal.HEX.fullmatch(str(ending["result_sha256"]))
                or entry.get("result_sha256") != ending["result_sha256"]
                or "checkout_retry" in transfer and receipts.get(ending["request_id"]) != previous["source_commit"]):
            raise ValueError("the private MENY cart recovery has no exact successful native receipt")


def validate_continuation(record, checkpoint):
    transfer = record["program_transfer"]
    step = transfer["checkout_continuation"]
    keys = {"from_build", "from_release", "to_release", "review_request_id", "receipts", "previous_transfer_sha256",
            "source_version", "source_publication", "source_checkpoint"}
    dots.object_fields(step, keys, keys)
    issuer = library.build_identity({**step["from_build"], "source_modified": False})
    prior = {k: v for k, v in transfer.items() if k != "checkout_continuation"}
    receipts = step["receipts"]
    review = checkpoint["calls"].get(step["review_request_id"], {})
    if ("checkout_retry" not in prior or record.get("checkout_retry", {}).get("original") != prior["checkout_retry"]
            or step["previous_transfer_sha256"] != dots.digest(dots.encoded(prior))
            or issuer != step["from_build"] or issuer["source_commit"] in prior["past_commits"]
            or record["build"]["source_commit"] == issuer["source_commit"]
            or step["from_release"] != prior["to_release"] or not RELEASE.fullmatch(str(step["to_release"]))
            or step["to_release"] in (prior["from_release"], step["from_release"])
            or type(step["source_version"]) is not int or not 0 < step["source_version"] < record["version"]
            or not all(journal.HEX.fullmatch(str(step[k])) for k in ("source_publication", "source_checkpoint"))
            or not isinstance(receipts, dict) or not 0 < len(receipts) <= journal.MAX_COMMANDS
            or receipts.keys() & prior["receipt_commits"].keys() or step["review_request_id"] not in receipts
            or record["version"] == step["source_version"] + 1 and (
                step["source_checkpoint"] != record["checkpoint"]["sha256"]
                or receipts.keys() != checkpoint["calls"].keys() - prior["receipt_commits"].keys())
            or (review.get("operation"), review.get("action")) != ("checkout", "prepare_native")
            or any(not journal.UUID.fullmatch(identifier) or not journal.HEX.fullmatch(str(digest))
                   or checkpoint["calls"].get(identifier, {}).get("result_sha256") != digest for identifier, digest in receipts.items())):
        raise ValueError("the private MENY checkout continuation differs from its original transfer or sealed review receipts")


def receipt_builds(record, request_id, found):
    current = record["build"]["source_commit"]
    history = record.get("program_transfer", {})
    prior = history.get("receipt_commits", {})
    enrolled = (history.get("past_commits") or [current])[0]
    if not found:
        return {"issuing_build": None, "witnessing_build": None, "build_provenance": "not_found"}
    if request_id in record.get("pre_registration_requests", []) or (request_id in prior and prior[request_id] is None):
        return {"issuing_build": None, "witnessing_build": enrolled, "build_provenance": "pre_registration"}
    if (history or "pre_registration_requests" in record or request_id == record["request_id"]
            or any(stage["request_id"] == request_id for stage in record["spent"].values())):
        issuing = prior.get(request_id, current)
        step = history.get("checkout_continuation", {})
        if request_id in step.get("receipts", {}):
            issuing = step["from_build"]["source_commit"]
        return {"issuing_build": issuing, "witnessing_build": issuing, "build_provenance": "registered_command"}
    # A legacy cold checkpoint has receipt hashes but no pre-enrollment UUID list or original seal bytes.
    return {"issuing_build": None, "witnessing_build": enrolled, "build_provenance": "issuer_unverified"}


def original_receipt_commits(root, record, calls):
    commits = dict(record.get("program_transfer", {}).get("receipt_commits", {}))
    for identifier in calls.keys() - commits.keys():
        receipt = _json(_read_file(root / "calls" / identifier / "result.json", 8 * 1024 * 1024))
        ending = receipt.pop("native_library_ending", None)
        if ending is None and ("pre_registration_requests" not in record or identifier in record["pre_registration_requests"]):
            commits[identifier] = None
            continue
        if (not isinstance(ending, dict) or ending.get("registration") != record["registration"]
                or ending.get("request_id") != identifier or ending.get("result_sha256") != dots.digest(dots.encoded(receipt))
                or any(not journal.HEX.fullmatch(str(ending.get(key))) for key in ("publication", "snapshot"))
                or identifier in record.get("pre_registration_requests", [])):
            raise ValueError("restore the original MENY receipt with its matching private registration seal")
        commits[identifier] = record["build"]["source_commit"]
    return commits


def cart_recovery_input(value):
    fields = {"original_request_id", "operation_id", "original_executor_retired"}
    dots.object_fields(value, fields, fields)
    if (not journal.UUID.fullmatch(str(value["original_request_id"])) or not OPERATION_ID.fullmatch(str(value["operation_id"]))
            or value["original_executor_retired"] is not True):
        raise ValueError("use the exact retired MENY add command and its cart operation ID")
    return value


def stopped_checkout_history(root, config, state, record, retry):
    from clients.dots_meny_cart_retirement import archived_singleton

    proof = checkout_retry.original_stop(root, config, state, record, **retry)
    saved = journal.open_snapshot(record["checkpoint"])
    previous = record.get("program_transfer", {})
    if ("checkout_retry" in previous or state.get("version") != native.STATE_VERSION or not native.native_household_idle(state)
            or any(state.get(key) for key in ("protected_results", "protected_requests", "native_cart_legacy_reset",
                                               native.TAB_REBIND, native.TAB_HISTORY))):
        raise ValueError("only an idle original MENY household with one stopped checkout can change programs")
    older_cart = previous.get("cart_recovery")
    if older_cart and ("cart_recovery_ending" not in record or not archived_singleton(state, older_cart)):
        raise ValueError("retain the exact completed earlier MENY cart recovery")
    calls = saved["calls"]
    if not all("result_sha256" in entry for entry in calls.values()):
        raise ValueError("a MENY command without a verified ending prevents a program transfer")
    issuers = original_receipt_commits(root, record, calls)
    for identifier, entry in calls.items():
        operation, action = entry["operation"], entry["action"]
        if (operation, action or journal.DEFAULT_READ_ACTIONS.get(operation)) in journal.READ_ONLY_COMMANDS:
            continue
        request = _json(_read_file(root / "calls" / identifier / "intent.json", native.MAX_LINE))["input"]["request"]
        if operation == "setup" and (action in (None, "show")
                                     or request == {"operation": "setup", "action": "apply", "keep_current": True}):
            continue
        if issuers[identifier] is not None:
            if (operation, action) == ("native_cart_policy", "set"):
                native.validate_cart_policy(request, config)
                continue
            if (operation, action) == ("cart", "accept_current"):
                if entry["ok"] is False and not entry["evidence"]:
                    continue
                if entry["ok"] is True and older_cart and dots.encoded(request) == dots.encoded(acceptance(older_cart)):
                    continue
            if ((operation == "cart" and action in {"ensure", "clear", "reconcile_change"})
                    or (operation == "delivery" and action in {"prepare", "select", "reconcile", "accept_current"})
                    or (operation, action) == ("checkout", "prepare_native")):
                continue
            if operation == "checkout":
                # The sole consumed merchant stage belongs to the identified positive stop.
                # Earlier history timeouts and negative observation commands issued no permit.
                if (action == "submit_native" and identifier == retry["original_request_id"]
                        or (action in {"submit_native", "inspect_pending", "reconcile_native", "review_unknown"}
                            and entry["ok"] is False and not entry["evidence"])
                        or (action == "reconcile_native" and request.get("checkout_id") == retry["checkout_id"]
                            and entry["evidence"].get("recorded_status") == "checkout_not_submitted")):
                    continue
        raise ValueError("unrelated original MENY shopping history prevents the stopped checkout transfer")
    for batch, attempt in saved["cart_dispatch"].items():
        if older_cart and batch == older_cart["batch_sha256"]:
            continue
        frame = attempt.get("frame.json", {})
        ack = attempt.get("ack.json", {})
        origin = calls.get(frame.get("command_id"), {})
        if (not ack or frame.get("batch_sha256") != batch or not journal.UUID.fullmatch(str(frame.get("call_id")))
                or (origin.get("operation"), origin.get("action")) not in {("cart", "ensure"), ("cart", "clear")}
                or any(ack.get(key) != frame.get(key) for key in ("command_id", "call_id"))
                or "frame_sha256" in ack and ack["frame_sha256"] != frame.get("frame_sha256")):
            raise ValueError("an unresolved MENY cart dispatch prevents the stopped checkout transfer")
    return issuers, proof


def cart_history_request(request, identifier, recovery, config):
    if identifier == recovery["original_request_id"]:
        return (request.get("operation"), request.get("action")) == ("cart", "ensure")
    if (request.get("operation"), request.get("action")) == ("native_cart_policy", "set"):
        native.validate_cart_policy(request, config)
        return True
    if (request.get("operation"), request.get("action")) == ("cart", "reconcile_change"):
        # The entire command and dispatch history must contain exactly one possible add.
        return (request.keys() <= {"operation", "action", "operation_id"} | native.CART_PROJECTION_FIELDS
                and request.get("operation_id", recovery["operation_id"]) == recovery["operation_id"])
    return False


def transferable_history(root, config, state, record, recovery):
    checkpoint = journal.snapshot(root)
    if checkpoint["sha256"] != record["checkpoint"]["sha256"]:
        raise ValueError("restore the exact current private MENY household before changing its program")
    saved = journal.open_snapshot(checkpoint)
    if (record["phase"] != "ready" or record["permit"] is not None or record["spent"] or record.get("verified_order")
            or record.get("linked_orders") or config.get("allow_cart_writes") or native.cart_writes_enabled(config, state)
            or state.get("version") != native.STATE_VERSION or not config.get("browser_binding")
            or any(state.get(key) for key in ("cart_change_receipts", "protected_results", "protected_requests",
                                               "native_meny_unknown_receipts", "native_cart_legacy_reset",
                                               native.TAB_REBIND, native.TAB_HISTORY))):
        raise ValueError("only the original idle MENY household before any store permission can change programs")
    allowed = {"native_config_sha256", "native_cart_writes_enabled"}
    proof = None
    if recovery is None:
        if saved["cart_dispatch"] or not native.native_household_idle(state):
            raise ValueError("keep the issuing MENY program with its original store operation")
    else:
        from clients.dots_meny_cart_retirement import original_singleton
        allowed |= {"pending_cart_change", "native_cart_dispatch_protocol"}
        proof = original_singleton(root, config, state, record, recovery["original_request_id"], recovery["operation_id"])
        if set(saved["cart_dispatch"]) != {proof["batch_sha256"]} or record.get("cart_recovery_ending"):
            raise ValueError("a recovery transfer requires this sole original MENY cart dispatch")
    if any(state.get(key) for key in journal.STATE_KEYS - allowed) or state.get("managed_product_apply_fence"):
        raise ValueError("another MENY transaction prevents this program transfer")
    setup = saved["calls"].get(record["setup_request_id"], {})
    if setup.get("ok") is not True or setup.get("operation") != "setup":
        raise ValueError("restore the original completed MENY setup receipt before changing programs")
    for identifier, entry in saved["calls"].items():
        if "result_sha256" not in entry:
            raise ValueError("a MENY command without a verified ending prevents a program transfer")
        request = _json(_read_file(root / "calls" / identifier / "intent.json", native.MAX_LINE))["input"]["request"]
        operation = request["operation"]
        default = "show" if operation == "setup" else journal.DEFAULT_READ_ACTIONS.get(operation)
        if (operation, request.get("action", default)) in journal.READ_ONLY_COMMANDS:
            continue
        if (set(request) == {"operation", "action", "keep_current"} and operation == "setup"
                and request["action"] == "apply" and request["keep_current"] is True):
            continue
        if recovery is not None and cart_history_request(request, identifier, recovery, config):
            continue
        raise ValueError("use the issuing MENY program for a household with store or configuration changes")
    return saved["calls"], proof


def active_cart_recovery(record):
    if "cart_recovery_ending" not in record:
        return record.get("program_transfer", {}).get("cart_recovery")
    return None


def recovery_summary(record):
    proof = active_cart_recovery(record)
    if proof:
        return {"required_action": "cart.accept_current", "original_request_id": proof["original_request_id"],
                "operation_id": proof["operation_id"]}
    return {}


def acceptance(proof):
    return {"operation": "cart", "action": "accept_current", "operation_id": proof["operation_id"],
            "original_request_id": proof["original_request_id"], "cart_digest": native.Application._cart_digest({}),
            "accept_unknown_dispatch": True, "original_executor_retired": True, "sole_cart_custody": True,
            "no_pending_clicks": True}


def check_recovery_request(record, request):
    proof = active_cart_recovery(record)
    if proof and request not in ({"operation": "cart", "action": "get"}, {"operation": "native_cart_policy", "action": "show"}):
        # JSON encoding distinguishes boolean owner confirmations from numbers.
        if dots.encoded(request) != dots.encoded(acceptance(proof)):
            raise ValueError("use only the original owner-authorized empty-cart recovery until its receipt is verified")


def recovery_ending(root, record, command):
    proof = active_cart_recovery(record)
    if not proof or command.get("ok") is not True or (command.get("operation"), command.get("action")) != ("cart", "accept_current"):
        return {}
    from clients.dots_meny_cart_retirement import archived_singleton
    directory = root / "calls" / record["request_id"]
    request = _json(_read_file(directory / "intent.json", native.MAX_LINE))["input"]["request"]
    check_recovery_request(record, request)
    state = _json(_read_file(root / "state/state.json", MAX_HOUSEHOLD_STATE))
    config = native.configuration(_json(_read_file(root / "config.json", native.MAX_LINE)))
    review = archived_singleton(state, proof)
    result = _json(_read_file(directory / "result.json", 8 * 1024 * 1024))["result"]
    if (not review or state.get("pending_cart_change") or native.cart_writes_enabled(config, state)
            or not native.native_household_idle(state) or result.get("status") != "owner_accepted_cart"
            or result.get("historical_dispatch") != "unknown" or result.get("cart_write_pending") is not False
            or result.get("writes_enabled") is not False or result.get("readback") != "empty_unreserved_ordinary_cart"
            or dots.timestamp(result["observed_at"]) < dots.timestamp(review["observed_at"])):
        raise ValueError("retain the recovery-only MENY registration until the exact empty-cart archival receipt is verified")
    return {"cart_recovery_ending": {"request_id": record["request_id"], "result_sha256": command["result_sha256"]}}


def interrupted_acceptance(root, record, request, before, current):
    """Retain the restriction when a stopped authenticated read has no atomic ending."""
    proof = active_cart_recovery(record)
    if not proof or dots.encoded(request) != dots.encoded(acceptance(proof)):
        return False
    if current["state_sha256"] == before["state_sha256"]:
        return current["transactions"] == before["transactions"]
    from clients.dots_meny_cart_retirement import archived_singleton
    state = _json(_read_file(root / "state/state.json", MAX_HOUSEHOLD_STATE))
    if not archived_singleton(state, proof) or state.get("pending_cart_change") is not None:
        return False
    receipt = state["cart_change_receipts"].pop(proof["operation_id"])
    pending = before["transactions"].get("pending_cart_change")
    if not pending or receipt["original_operation"] != pending or state["cart_change_receipts"]:
        return False
    state["pending_cart_change"] = pending
    # Before the first batch the cart receipt map can be either absent or empty.
    for key_present in (True, False):
        if not key_present:
            del state["cart_change_receipts"]
        data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        if dots.digest(data) == before["state_sha256"]:
            return True
    return False


def selected_delivery_receipt(root, identifier, quote):
    directory = root / "calls" / identifier
    request = _json(_read_file(directory / "intent.json", native.MAX_LINE))["input"]["request"]
    output = _json(_read_file(directory / "result.json", 8 * 1024 * 1024))
    result = output.get("result", {})
    review = result.get("review", {})
    slot = quote["delivery"]["slot_ref"]
    return (request == {"operation": "delivery", "action": "prepare", "slot_ref": slot} and output["ok"] is True
            and result.get("status") == "delivery_already_selected" and result.get("dispatch") is False
            and "review_id" not in result and review.get("window", {}).get("slot_ref") == slot
            and review.get("delivery_address_sha256") == quote["address_sha256"]
            and review.get("cart_count") == sum(item["quantity"] for item in quote["cart_items"]))


def continued_review(root, config, state, record, stop_ids, review_id):
    history = record["program_transfer"]
    proof = history.get("checkout_retry") or {}
    retry = record.get("checkout_retry") or {}
    if (not proof or retry.get("original") != proof or any(proof.get(k) != v for k, v in stop_ids.items())
            or not checkout_retry.available(record) or retry["checkout_id"] != review_id or "incomplete_review" in retry
            or record["phase"] != "ready" or record["permit"] is not None or state.get("version") != native.STATE_VERSION
            or proof["binding_sha256"] != dots.digest(dots.encoded(config["browser_binding"]))):
        raise ValueError("continue only the exact original unused MENY checkout retry with a sealed read-only review")
    checkout_retry.require_clear(state, record)
    saved = journal.open_snapshot(record["checkpoint"])
    calls = saved["calls"]
    issuer = record["build"]["source_commit"]
    new_receipts = {}
    current = state.get(native.dots_meny_checkout.STATE_KEY) or {}
    if dots.digest(dots.encoded(current.get("quote"))) != proof["quote_sha256"]:
        raise ValueError("restore the exact original quoted MENY checkout before continuing its review")
    # Each command since the preceding transfer must have its actual registered ending.
    provenance = original_receipt_commits(root, record, calls)
    for identifier in calls.keys() - history["receipt_commits"].keys():
        entry = calls[identifier]
        operation = entry.get("operation")
        action = (operation, "show" if operation == "setup" and entry.get("action") is None else entry.get("action"))
        if (provenance.get(identifier) != issuer or not entry.get("result_sha256")
                or (action not in journal.READ_ONLY_COMMANDS and action != ("checkout", "prepare_native")
                    and not (action == ("delivery", "prepare") and selected_delivery_receipt(root, identifier, current["quote"])))):
            raise ValueError("another store operation or an unfinished receipt prevents this MENY checkout continuation")
        new_receipts[identifier] = entry["result_sha256"]
    entry = calls.get(review_id, {})
    intent = {"input": {"request_id": review_id, "request": {"operation": "checkout", "action": "prepare_native"}},
              "config_sha256": saved["config_sha256"]}
    if (review_id not in new_receipts or entry.get("intent_sha256") != dots.digest(dots.encoded(intent))
            or not (checkout_retry.completed_review(saved, review_id) or entry.get("ok") is False and not entry.get("evidence"))):
        raise ValueError("verify the successful or failed read-only MENY preparation on its original issuing program")
    current_id = current.get("checkout_id")
    if current.get("status") == "checkout_not_submitted" and current_id == proof["checkout_id"] and entry["ok"] is False:
        checkout_retry.validate_original(proof, record, saved)
    else:
        binding = config["browser_binding"]
        expected = review_id if entry["ok"] else retry.get("previous_review")
        if (current.get("status") != "checkout_review" or current_id != expected or not checkout_retry.completed_review(saved, current_id)
                or current.get("tab") != binding["tab_id"] or current.get("account") != {k: v for k, v in binding.items() if k != "tab_id"}
                or set(current) != {"status", "checkout_id", "quote", "account", "tab", "review_digest", "hold_expires_at", "expires_at"}):
            raise ValueError("restore the exact original stopped MENY checkout or its sealed matching replacement review")
        receipt = _json(_read_file(root / "calls" / current_id / "result.json", 8 * 1024 * 1024))
        if receipt.get("result") != native.dots_meny_checkout.view(current):
            raise ValueError("the current MENY review differs from its independently sealed original result")
    return new_receipts


def continue_checkout(root, config, state, record, target, local, pin, selected, source, stop_ids, review_id):
    history = record.get("program_transfer", {})
    step = history.get("checkout_continuation")
    pinned = library.build_identity(pin["build"])
    if record["checkpoint"]["sha256"] != journal.snapshot(root)["sha256"]:
        raise ValueError("restore the exact private MENY checkout checkpoint before continuing the program")
    if step is not None:
        prior = step["from_build"]
        if (record["build"] != target["build"] or prior["source_commit"] != source
                or step["to_release"] != selected["release"] or step["review_request_id"] != review_id
                or any(history["checkout_retry"][k] != v for k, v in stop_ids.items())
                or not (pin == selected or pinned == prior and pin["release"] == step["from_release"])
                or local not in (target, {**target, "build": prior})):
            raise ValueError("resume the exact same private MENY checkout continuation")
        return record
    prior = record["build"]
    if (not history.get("checkout_retry") or prior["source_commit"] != source or pinned != prior
            or target["build"]["source_commit"] in history["past_commits"] or local != {**target, "build": prior}
            or pin["release"] != history["to_release"] or selected["release"] in {pin["release"], history["from_release"]}):
        raise ValueError("use the original transferred MENY checkout and a new verified program")
    receipts = continued_review(root, config, state, record, stop_ids, review_id)
    transfer = {**history, "checkout_continuation": {
        "from_build": prior, "from_release": pin["release"], "to_release": selected["release"], "review_request_id": review_id,
        "receipts": receipts, "previous_transfer_sha256": dots.digest(dots.encoded(history)), "source_version": record["version"],
        "source_publication": record["publication"], "source_checkpoint": record["checkpoint"]["sha256"]}}
    validate_transfer({**record, "version": record["version"] + 1, "build": target["build"], "program_transfer": transfer},
                      journal.open_snapshot(record["checkpoint"]))
    private = journal.Journal(root, record)
    private.publish("ready", build=target["build"], program_transfer=transfer)
    return private.record


def select_current(root, pin_path, pin, selected, value):
    fields = {"library_file_id", "registration", "from_commit", "to_commit"}
    modes = {"cart_recovery", "checkout_retry", "continue_checkout_retry"}
    dots.object_fields(value, fields | modes, fields)
    if len(modes & value.keys()) > 1:
        raise ValueError("select one exact original MENY operation for this program transfer")
    recovery = cart_recovery_input(value["cart_recovery"]) if "cart_recovery" in value else None
    retry = checkout_retry.retry_input(value["checkout_retry"]) if "checkout_retry" in value else None
    continuation = None
    if "continue_checkout_retry" in value:
        continuation = value["continue_checkout_retry"]
        fields = checkout_retry.IDS | {"original_executor_stopped", "review_request_id"}
        dots.object_fields(continuation, fields, fields)
        stop_ids = checkout_retry.retry_input({k: v for k, v in continuation.items() if k != "review_request_id"})
        review_id = continuation["review_request_id"]
        if not isinstance(review_id, str) or not journal.UUID.fullmatch(review_id):
            raise ValueError("use the exact sealed MENY checkout review request UUID")
    old_commit, new_commit = value["from_commit"], value["to_commit"]
    if (not all(isinstance(v, str) and COMMIT.fullmatch(v) for v in (old_commit, new_commit))
            or old_commit == new_commit):
        raise ValueError("specify the distinct exact issuing and selected MENY commits")
    target = journal.binding(root, value["library_file_id"], value["registration"])
    pinned = library.build_identity(pin["build"])
    if (target["build"] != library.build_identity(selected["build"]) or target["build"]["source_commit"] != new_commit
            or pin["root"] != str(root) or selected["root"] != str(root) or pin["phase"] != "ready"
            or selected["phase"] != "ready"):
        raise ValueError("the selected installed MENY program or its original ready pin differs")
    # The installed foreground launcher already owns the installer lock. Users of
    # the standalone native protocol take these registration, command and target locks.
    with ExitStack() as locks:
        _read_file(root / ".native-library.lock", 0)
        locks.enter_context(file_lock(root / ".native-library.lock"))
        _read_file(root / "command.lock", 0)
        locks.enter_context(file_lock(root / "command.lock"))
        if install.bounded_json(pin_path) != pin:
            raise ValueError("the installed MENY pin changed before the program transfer")
        config_data = _read_file(root / "config.json", native.MAX_LINE)
        config = native.configuration(_json(config_data))
        if not config.get("browser_binding"):
            raise ValueError("restore the original bound MENY household and target registry")
        native.native_ownership(locks, root, config, new=False, active_tab=config["browser_binding"]["tab_id"])
        native.lock_core_files(locks, root / "state")
        _, state, active = native.load_bound_state(root, config_data, config)
        if active != config:
            raise ValueError("only the original read-only MENY browser binding can change programs")
        path = root / journal.MARKER
        local = _json(_read_file(path, 4096))
        record = journal.read_record(root, target["file"], target["registration"])
        if any(record.get(key) != expected for key, expected in target.items() if key != "build"):
            raise ValueError("the selected private MENY file belongs to a different household")
        if continuation is not None:
            record = continue_checkout(root, config, state, record, target, local, pin, selected, old_commit, stop_ids, review_id)
        elif "checkout_continuation" in record.get("program_transfer", {}):
            raise ValueError("use the original verified MENY checkout continuation and its exact review")
        elif record["build"]["source_commit"] == old_commit:
            previous = record["build"]
            history = record.get("program_transfer", {})
            past = [*history.get("past_commits", []), old_commit]
            if (new_commit in past or pinned != previous or local != {**target, "build": previous}
                    or pin["release"] == selected["release"]
                    or history and history["to_release"] != pin["release"]):
                raise ValueError("use the original issuing MENY pin and a newly selected verified program")
            if retry is not None:
                issuers, stopped = stopped_checkout_history(root, config, state, record, retry)
            else:
                calls, proof = transferable_history(root, config, state, record, recovery)
                issuers = original_receipt_commits(root, record, calls)
            transfer = {"from_build": previous, "from_release": pin["release"], "to_release": selected["release"],
                        "past_commits": past, "receipt_commits": issuers}
            if recovery is not None:
                if transfer["receipt_commits"].get(proof["original_request_id"]) != old_commit:
                    raise ValueError("only the exact original registered MENY add can transfer for recovery")
                transfer["cart_recovery"] = proof
            if retry is not None:
                if "cart_recovery" in history:
                    transfer["cart_recovery"] = history["cart_recovery"]
                transfer["checkout_retry"] = stopped
                validate_transfer({**record, "build": target["build"], "program_transfer": transfer},
                                  journal.open_snapshot(record["checkpoint"]))
            private = journal.Journal(root, record)
            private.publish("ready", build=target["build"], program_transfer=transfer)
            record = private.record
        else:
            transfer = record.get("program_transfer", {})
            previous = transfer.get("from_build", {})
            stopped = transfer.get("checkout_retry")
            proof = transfer.get("cart_recovery") if stopped is None else None
            if (record["build"] != target["build"] or previous.get("source_commit") != old_commit
                    or transfer.get("to_release") != selected["release"]
                    or (retry is None) != (stopped is None)
                    or (stopped and any(stopped[key] != retry[key] for key in checkout_retry.IDS))
                    or (recovery is None) != (proof is None)
                    or (proof and any(proof[key] != recovery[key] for key in ("original_request_id", "operation_id")))
                    or not (pin == selected or (pinned == previous and pin["release"] == transfer.get("from_release")))
                    or local not in (target, {**target, "build": previous})):
                raise ValueError("resume the original verified MENY program transfer with its exact commits")
            if recovery is None and retry is None:
                transferable_history(root, config, state, record, None)
            elif record["checkpoint"]["sha256"] != journal.snapshot(root)["sha256"]:
                raise ValueError("restore the exact current MENY recovery checkpoint before repairing its local pin")
        # Publication invalidates the old executable before the first local replacement.
        # After either local failure, the same private transfer proves both intended local values.
        if local != target:
            install.write_json(path, target)
        if pin != selected:
            install.write_json(pin_path, selected)
        return {"status": "native_program_selected", "previous_source_commit": old_commit, "source_commit": new_commit,
                "version": record["version"], **recovery_summary(record), "dispatch": False}


def protocol(root, pin_path, pin, selected):
    with native.input_mode():
        native.emit({"kind": "core_ready", "input_max_bytes": native.MAX_LINE})
        try:
            value = native.Input().line(time.monotonic() + 60)
            result = select_current(root, pin_path, pin, selected, value)
        except (native.HouseholdError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            return {"kind": "core_result", "ok": False, "error": str(exc)}, 1
        return {"kind": "core_result", "ok": True, "result": result}, 0

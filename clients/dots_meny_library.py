"""Fence one private native MENY household with the Dot's versioned Library file."""
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import gzip
import io
import json
import os
import re
import secrets
import sys
import time
import uuid

from clients import dots, dots_meny_cancellation, dots_meny_checkout, dots_meny_checkout_retry, dots_meny_delivery, dots_meny_edit
import hosted_oda_library as library
from on_demand import MAX_HOUSEHOLD_STATE, _json, _read_file
from runtime_ownership import file_lock


SEED = b"Meal Concierge native MENY journal v1"
MARKER = "native-meny-library.json"
FORMAT = "meal-concierge-native-meny-v1"
TRANSFERRED_FORMAT = "meal-concierge-native-meny-v2"
MAX_ARCHIVE = 4 * 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
READS = {"read", "checkout_review", "cancellation_review"}
ACTIONS = {"library-bind", "library-call", "library-inspect", "library-finish", "library-reconcile"}
RECOVERY = {("cart", "reconcile_change"), ("delivery", "reconcile"), ("checkout", "reconcile_native"),
            ("orders", "change_reconcile"), ("orders", "cancel_reconcile")}
UNMETERED_HANDOFFS = {("checkout", "prepare"), ("orders", "change_approve"), ("orders", "change_handoff")}
STAGES = {("checkout", "prepare_native"): "checkout_merchant_submission",
          ("checkout", "submit_native"): "checkout_merchant_submission",
          ("checkout", "request_vipps"): "checkout_vipps_phone_request",
          ("orders", "change_begin"): "orders_merchant_submission",
          ("orders", "change_submit"): "orders_merchant_submission",
          ("orders", "change_request_vipps"): "orders_vipps_phone_request",
          ("orders", "cancel_confirm"): "orders_order_cancellation"}
READ_ONLY_COMMANDS = {("cart", "get"), ("orders", "list"), ("orders", "get"), ("catalog", "products"),
                      ("catalog", "recipes"), ("delivery", "list"), ("delivery", "options"), ("native_cart_policy", "show"), ("setup", "show")}
DEFAULT_READ_ACTIONS = {"cart": "get", "orders": "list", "delivery": "list"}


STORE_OPERATIONS = {"cart", "catalog", "checkout", "delivery", "native_cart_policy", "orders", "setup"}
# Each record of a dedicated test has a small receipt irrespective of the size
# of the catalog/household data originally returned by the native application.
MAX_COMMANDS = 2048
RESERVED_COMMANDS = 64
STATE_KEYS = {dots_meny_checkout.STATE_KEY, dots_meny_edit.STATE_KEY, dots_meny_delivery.STATE_KEY,
              dots_meny_cancellation.FRAME_KEY, *dots_meny_delivery.ORDINARY,
              "native_cart_writes_enabled", "native_config_sha256", "native_cart_dispatch_protocol"}


def saved_calls(root, config, original, omit_ending):
    from clients.dots_session import historical_config_digests, receipt_evidence
    bindings = {dots.digest(_read_file(root / "config.json", 65536)), *historical_config_digests(config, original)}
    records = {}
    for entry in dots.existing_root(root / "calls").iterdir():
        if not UUID.fullmatch(entry.name) or len(records) >= MAX_COMMANDS:
            raise ValueError("unsupported native command history or command limit")
        dots.existing_root(entry)
        result = {}
        intent_path = entry / "intent.json"
        if os.path.lexists(intent_path):
            data = _read_file(intent_path, 65536)
            intent = _json(data)
            envelope = intent["input"]
            if (intent.get("config_sha256") not in bindings or envelope["request_id"] != entry.name
                    or envelope["request"].get("operation") not in STORE_OPERATIONS):
                raise ValueError("enroll a dedicated native MENY shopping household")
            request = envelope["request"]
            operation = request["operation"]
            result.update(intent_sha256=dots.digest(data), operation=operation,
                          action=request.get("action", DEFAULT_READ_ACTIONS.get(operation)))
            ending = entry / "result.json"
            if entry.name != omit_ending and os.path.lexists(ending):
                data = _read_file(ending, 8 * 1024 * 1024)
                outcome = _json(data)
                result.update(result_sha256=dots.digest(data), ok=outcome["ok"],
                              evidence=receipt_evidence(request, outcome, entry.name, config["browser_binding"]))
                # The native handler only publishes checkout_confirmed after linking
                # a direct return and independently checking the entire original receipt.
                payload = outcome.get("result", {})
                if (request["operation"] == "checkout" and request.get("action") == "reconcile_native"
                        and outcome["ok"] is True and payload.get("status") == "checkout_confirmed"
                        and payload.get("checkout_id") == request.get("checkout_id")
                        and re.fullmatch(r"[0-9]{1,20}", str(payload.get("order_id", "")))):
                    result["evidence"]["verified_order_id"] = payload["order_id"]
        elif os.path.lexists(entry / "result.json"):
            raise ValueError("a native command ending has no original intent")
        records[entry.name] = result
    return records


def snapshot(root, *, omit_ending=None):
    state_dir = dots.existing_root(root / "state")
    config_bytes = _read_file(root / "config.json", 65536)
    state_bytes = _read_file(state_dir / "state.json", MAX_HOUSEHOLD_STATE)
    original = _json(state_bytes)
    attempts = {}
    dispatch = state_dir / "native-cart-dispatch"
    if os.path.lexists(dispatch):
        for entry in dots.existing_root(dispatch).iterdir():
            if not HEX.fullmatch(entry.name) or len(attempts) >= MAX_COMMANDS:
                raise ValueError("unsupported native cart journal or record limit")
            dots.existing_root(entry)
            attempts[entry.name] = {name: _json(_read_file(entry / name, 65536))
                                    for name in ("frame.json", "ack.json") if os.path.lexists(entry / name)}
    data = dots.encoded({
        "config_sha256": dots.digest(config_bytes), "state_sha256": dots.digest(state_bytes),
        "transactions": {key: original[key] for key in STATE_KEYS if key in original},
        "calls": saved_calls(root, _json(config_bytes), original, omit_ending), "cart_dispatch": attempts,
    })
    if len(data) > MAX_ARCHIVE:
        raise ValueError("native MENY journal exceeds the private checkpoint limit")
    return {"sha256": dots.digest(data), "gzip": base64.b64encode(gzip.compress(data, mtime=0)).decode()}


def open_snapshot(checkpoint):
    compressed = base64.b64decode(checkpoint["gzip"], validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as archive:
        data = archive.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE or dots.digest(data) != checkpoint["sha256"]:
        raise ValueError("private native MENY checkpoint changed")
    return _json(data)


def binding(root, file_id, registration):
    if (not isinstance(file_id, str) or not library.FILE_ID.fullmatch(file_id)
            or not isinstance(registration, str) or not HEX.fullmatch(registration)):
        raise ValueError("use the original private MENY file and registration")
    from service import BUILD_IDENTITY
    return {"format": FORMAT, "file": file_id, "registration": registration,
            "build": library.build_identity(BUILD_IDENTITY),
            "owner": dots.digest(dots.encoded([str(root), dots.digest(_read_file(root / "config.json", 65536))]))}


def read_record(staging, file_id, registration):
    if (not isinstance(file_id, str) or not library.FILE_ID.fullmatch(file_id)
            or not isinstance(registration, str) or not HEX.fullmatch(registration)):
        raise ValueError("use the original private MENY file and registration")
    version, data = library.read_current(staging, file_id, sys.stdin.buffer, sys.stdout)
    record = _json(data)
    if (not isinstance(record, dict) or record.get("format") not in (FORMAT, TRANSFERRED_FORMAT)
            or record.get("file") != file_id or record.get("registration") != registration
            or type(record.get("version")) is not int or record["version"] != version
            or record.get("phase") not in {"ready", "command", "permit", "linked_order"}
            or not HEX.fullmatch(str(record.get("publication", "")))):
        raise ValueError("read the latest enrolled MENY journal from its original private file")
    digest = record.pop("record_sha256", None)
    if digest != dots.digest(dots.encoded(record)):
        raise ValueError("the private native MENY record does not match its publication digest")
    if (record["format"] == TRANSFERRED_FORMAT) != ("program_transfer" in record):
        raise ValueError("the private MENY program-transfer format differs from its recorded history")
    record["format"] = FORMAT  # The original local registration stays bound across an installed transfer.
    if (not HEX.fullmatch(str(record.get("owner", "")))
            or not UUID.fullmatch(str(record.get("setup_request_id", "")))
            or (record.get("request_id") is None and (record["phase"] != "ready"
                or (version != 1 and "program_transfer" not in record)))
            or (record.get("request_id") is not None and not UUID.fullmatch(str(record["request_id"])))
            or "permit" not in record or not isinstance(record.get("spent"), dict)):
        raise ValueError("the private MENY command record is incomplete")
    for stage, item in record["spent"].items():
        if (stage not in {"checkout_merchant_submission", "orders_merchant_submission", "checkout_vipps_phone_request",
                          "orders_vipps_phone_request", "orders_order_cancellation"}
                or not isinstance(item, dict) or set(item) != {"request_id", "call_id"}
                or not all(UUID.fullmatch(str(v)) for v in item.values())):
            raise ValueError("invalid consumed MENY test permission")
    links = record.get("linked_orders", {})
    if (not isinstance(links, dict) or len(links) > MAX_COMMANDS
            or any(not UUID.fullmatch(identifier) or not isinstance(order, str) or not re.fullmatch(r"[0-9]{1,20}", order)
                   for identifier, order in links.items())):
        raise ValueError("invalid linked MENY order receipt")
    library.build_identity({**record["build"], "source_modified": False})
    saved = open_snapshot(record["checkpoint"])
    if "checkout_retry" in record:
        dots_meny_checkout_retry.validate_retry(record, saved)
    if "pre_registration_requests" in record:
        original = record["pre_registration_requests"]
        if (not isinstance(original, list) or len(original) > MAX_COMMANDS
                or any(not isinstance(identifier, str) or identifier not in saved["calls"] for identifier in original)
                or len(set(original)) != len(original)):
            raise ValueError("the original private MENY enrollment receipt list changed")
    if "program_transfer" in record:
        from clients.dots_meny_upgrade import validate_transfer
        validate_transfer(record, saved)
        if not record["program_transfer"]["receipt_commits"].keys() <= saved["calls"].keys():
            raise ValueError("a prior private MENY receipt is absent after the program transfer")
    return record


class Journal:
    def __init__(self, root, record):
        self.root = root
        self.record = record
        self.recovery_checkpoint = None
        self.stopped_checkout = None
        self.publication_seconds = 0.0

    def start(self, command):
        if (self.recovery_checkpoint or self.record["checkpoint"]["sha256"]) != snapshot(self.root)["sha256"]:
            raise ValueError("the local MENY journal changed before its command lock was acquired")
        request = command["request"]
        from clients.dots_meny_upgrade import check_recovery_request
        check_recovery_request(self.record, request)
        action = (request["operation"], request.get("action"))
        if action in UNMETERED_HANDOFFS:
            raise ValueError("use the original witnessed merchant or wallet stage for a private handoff")
        if action == ("delivery", "select"):
            require_sealed_renewal(self.root, self.record, request)
        fields = {}
        if self.stopped_checkout is not None:
            fields["checkout_retry"] = dots_meny_checkout_retry.prepare(self.root, self.record, command, self.stopped_checkout)
        elif STAGES.get(action) in self.record["spent"]:
            if not (action == ("checkout", "submit_native") and dots_meny_checkout_retry.admits_submit(self.record, request)):
                raise ValueError("this single-order MENY trial already issued that store or wallet stage")
        if request["operation"] == "orders" and request.get("action", "list") not in {"list", "get"}:
            order = self.record.get("verified_order")
            transactions = open_snapshot(self.record["checkpoint"])["transactions"]
            if order is None and request["action"] == "change_begin" and transactions.get("pending_checkout"):
                raise ValueError("reconcile the original MENY operation before working on an order edit")
            edit = transactions.get(dots_meny_edit.STATE_KEY) or {}
            if (order is None or request.get("order_id", (edit.get("original") or {}).get("order_id")) != order["order_id"]
                    or "edit_id" in request and request["edit_id"] != edit.get("edit_id")):
                raise ValueError("this test may change or cancel only its independently verified new MENY order")
        self.publish("command", request_id=command["request_id"], input_sha256=dots.digest(dots.encoded(command)),
                     previous_request_id=self.record["request_id"] if self.recovery_checkpoint else None, permit=None, **fields)

    def check_checkout_retry(self, checkout_id, quote, orders, cart_sha256, binding):
        dots_meny_checkout_retry.check(self.record, checkout_id, quote, orders, cart_sha256, binding)

    def retain_delivery_hold(self, pending):
        prior = open_snapshot(self.record["checkpoint"])["transactions"].get(dots_meny_delivery.STATE_KEY) or {}
        original = ("review_id", "review_digest", "review", "binding", "browser_binding_sha256",
                    "dispatch_command_id", "call_id", "dispatch_emitted_at", "dispatch_expires_at")
        request = _json(_read_file(self.root / "calls" / self.record["request_id"] / "intent.json", 65536))["input"]["request"]
        if (self.record["phase"] not in {"permit", "command"} or request.get("operation") != "delivery"
                or request.get("action") not in {"select", "reconcile", "accept_current"}
                or any(request.get(k) != pending[k] for k in ("review_id", "review_digest"))
                or any(k not in pending or prior.get(k) != pending[k] for k in original)
                or not pending["review"].get("renewal") or pending.get("status") not in dots_meny_delivery.PENDING):
            raise ValueError("retain a hold only on its exact witnessed pending MENY renewal")
        self.publish(self.record["phase"], delivery_hold_evidence=pending["renewal_hold_observation"])

    def witness_checkout_review(self, review, binding):
        if self.record.get("checkout_retry"):
            from clients.dots_session import publish_native_record
            dots_meny_checkout_retry.check_review(self.record, review["checkout_id"], review["quote"], binding)
            publish_native_record(self.root / "calls" / review["checkout_id"] / "checkout-review.json",
                                  dots_meny_checkout_retry.review_witness(self.record, review))

    def witness_delivery_review(self, review):
        from clients.dots_session import publish_native_record
        if (self.record["phase"] != "command" or self.record["permit"] is not None
                or review["review_id"] != self.record["request_id"] or not review["review"].get("renewal")):
            raise ValueError("witness only the renewal review prepared by the original read-only MENY command")
        publish_native_record(self.root / "calls" / review["review_id"] / "delivery-review.json",
                              dots_meny_checkout_retry.review_witness(self.record, review))

    def publish(self, phase, **fields):
        previous = self.record
        candidate = {**previous, **fields, "version": previous["version"] + 1, "phase": phase,
                     "publication": secrets.token_hex(32), "checkpoint": snapshot(self.root)}
        wire = {**candidate, "format": TRANSFERRED_FORMAT} if "program_transfer" in candidate else candidate
        candidate_bytes = dots.encoded({**wire, "record_sha256": dots.digest(dots.encoded(wire))})
        started = time.monotonic()
        try:
            library.replace_current(self.root, previous["file"], previous["version"], candidate_bytes,
                                    sys.stdin.buffer, sys.stdout)
        except (OSError, ValueError):
            # Never forward the frame on an ambiguous acknowledgement. This live
            # process can still seal its genuine local ending against its own bytes.
            current, actual = library.read_current(self.root, previous["file"], sys.stdin.buffer, sys.stdout)
            if current == candidate["version"] and actual == candidate_bytes:
                self.record = candidate
            raise
        self.publication_seconds = time.monotonic() - started
        self.record = candidate

    def before_frame(self, frame, deadline):
        from clients.dots_meny_upgrade import active_cart_recovery
        if active_cart_recovery(self.record) and (frame["effect"] != "read" or frame["command_id"] != self.record["request_id"]
                or frame["operation"] not in {"verify_observation_context", "verify_new_cart", "get_cart"}):
            raise ValueError("the original cart recovery can only read its own ordinary MENY cart and account")
        if self.recovery_checkpoint and frame["effect"] != "read":
            raise ValueError("original MENY reconciliation cannot issue any store permit")
        if frame["operation"] == "read_meny_checkout_receipt":
            checkout = open_snapshot(snapshot(self.root))["transactions"][dots_meny_checkout.STATE_KEY]
            spent = self.record["spent"].get("checkout_merchant_submission") or {}
            if (not spent.get("call_id") or checkout.get("merchant", {}).get("call_id") != spent["call_id"]
                    or checkout.get("order_id") != frame["arguments"].get("order_id")):
                raise ValueError("the direct return does not match the original witnessed checkout")
            linked = dict(self.record.get("linked_orders", {}))
            linked[frame["command_id"]] = checkout["order_id"]
            self.publish("linked_order", linked_orders=linked)
            return
        if frame["effect"] in READS:
            return
        permit = {key: frame[key] for key in ("operation", "effect", "command_id", "call_id", "expires_at")}
        scheduled_cart = frame["effect"] == "cart_write" and "click_not_before" in frame
        if scheduled_cart:
            permit.update(storage_prepared_at=frame["storage_prepared_at"], click_not_before=frame["click_not_before"])
        permit["frame_sha256"] = dots.digest(dots.encoded(frame))
        spent = self.record["spent"].copy()
        fields = {}
        stage = None
        if frame["effect"] in {"merchant_submission", "vipps_phone_request", "order_cancellation"}:
            command = _json(_read_file(self.root / "calls" / frame["command_id"] / "intent.json", 65536))
            stage = command["input"]["request"]["operation"] + "_" + frame["effect"]
        if stage is not None:
            next_stage = {"request_id": frame["command_id"], "call_id": frame["call_id"]}
            if stage in spent:
                request = command["input"]["request"]
                if (stage != dots_meny_checkout_retry.STAGE or not dots_meny_checkout_retry.admits_submit(self.record, request)
                        or frame["operation"] != "submit_meny_checkout" or frame["command_id"] != self.record["request_id"]
                        or request.get("action") != "submit_native" or request["checkout_id"] != frame["arguments"]["checkout_id"]
                        or request.get("review_digest") != frame["arguments"].get("review_digest")
                        or request.get("approved_reservation_ore") != frame["arguments"]["quote"].get("reservation_ore")
                        or self.record.get("input_sha256") != dots.digest(dots.encoded(command["input"]))):
                    raise ValueError("this single-order MENY trial already issued that store or wallet stage")
                args = frame["arguments"]
                self.check_checkout_retry(args["checkout_id"], args["quote"], args["before_orders"],
                                          args["original_cart_sha256"], frame["browser_binding"])
                fields["checkout_retry"] = {**self.record["checkout_retry"], "replacement": next_stage}
            spent[stage] = next_stage
        self.publish("permit", permit=permit, spent=spent, **fields)
        # The live ordinary-cart sender can durably withdraw its own never-emitted
        # frame after a confirmed publication, including after its window closes.
        if not scheduled_cart and (time.monotonic() >= deadline or datetime.now(timezone.utc) >= dots.timestamp(frame["expires_at"])):
            raise ValueError("the original MENY permit expired during private publication")

    def finish(self):
        self.verify_ending()
        self.close()

    def close(self):
        current = open_snapshot(snapshot(self.root))
        command = current["calls"].get(self.record["request_id"], {})
        verified = command.get("evidence", {}).get("verified_order_id")
        order = self.record.get("verified_order")
        if verified:
            purchase = current["transactions"][dots_meny_checkout.STATE_KEY]
            spent = self.record["spent"].get("checkout_merchant_submission") or {}
            if (purchase.get("order_id") != verified or not spent.get("call_id")
                    or purchase.get("merchant", {}).get("call_id") != spent["call_id"]
                    or order is not None and order["order_id"] != verified):
                raise ValueError("the verified order differs from the private trial's original merchant submission")
            order = {"order_id": verified, "checkout_id": purchase["checkout_id"]}
        from clients.dots_meny_upgrade import recovery_ending
        self.publish("ready", verified_order=order, **recovery_ending(self.root, self.record, command))

    def seal(self, receipt):
        return {"registration": self.record["registration"], "publication": self.record["publication"],
                "request_id": self.record["request_id"], "result_sha256": dots.digest(dots.encoded(receipt)),
                "snapshot": snapshot(self.root, omit_ending=self.record["request_id"])["sha256"]}

    def verify_ending(self):
        path = self.root / "calls" / self.record["request_id"] / "result.json"
        receipt = _json(_read_file(path, 8 * 1024 * 1024))
        seal = receipt.pop("native_library_ending", None)
        if seal != self.seal(receipt):
            raise ValueError("the original process did not seal this exact ending and current native state")


def enroll(root, value, native):
    dots.object_fields(value, {"library_file_id", "registration", "setup_request_id"},
                       {"library_file_id", "registration", "setup_request_id"})
    marker = binding(root, value["library_file_id"], value["registration"])
    setup_id = value["setup_request_id"]
    receipt = native.command_receipt(root, {"request_id": setup_id})
    if receipt.get("status") != "completed" or receipt.get("operation") != "setup":
        raise ValueError("verify the original completed setup command before enrolling this MENY household")
    with ExitStack() as locks:
        locks.enter_context(file_lock(root / "command.lock"))
        config_data = _read_file(root / "config.json", native.MAX_LINE)
        config = native.configuration(_json(config_data))
        _, saved, active = native.load_bound_state(root, config_data, config)
        if (not config.get("browser_binding") or not native.native_household_idle(saved)
                or native.cart_writes_enabled(config, saved)):
            raise ValueError("enrollment needs the original idle bound household with cart writes disabled")
        native.native_ownership(locks, root, config, new=False, active_tab=active["browser_binding"]["tab_id"])
        path = root / MARKER
        exists = os.path.lexists(path)
        if exists and _json(_read_file(path, 4096)) != marker:
            raise ValueError("another private MENY registration already owns this household")
        version, data = library.read_current(root, marker["file"], sys.stdin.buffer, sys.stdout)
        if not exists:
            if version != 0 or data.strip() != SEED:
                raise ValueError("enroll the designated unused private MENY journal file")
            # Verify scope/capacity before recording a resumable enrollment intent.
            baseline = snapshot(root)
            if len(open_snapshot(baseline)["calls"]) > MAX_COMMANDS - RESERVED_COMMANDS:
                raise ValueError("the dedicated household needs room for checkout recovery and cancellation")
            native.publish_native_record(path, marker, 4096)
        if version == 0 and data.strip() == SEED:
            journal = Journal(root, {**marker, "version": 0, "setup_request_id": setup_id,
                                      "request_id": None, "permit": None, "spent": {},
                                      "pre_registration_requests": sorted(open_snapshot(snapshot(root))["calls"])})
            journal.publish("ready")
            return summary(journal.record)
        record = read_record(root, marker["file"], marker["registration"])
        if any(record.get(k) != v for k, v in marker.items()) or record.get("setup_request_id") != setup_id:
            raise ValueError("the original private MENY registration differs")
        return summary(record)


def summary(record):
    from clients.dots_meny_upgrade import recovery_summary
    return {"status": "private_native_journal", "phase": record["phase"], "version": record["version"],
            "request_id": record["request_id"], "checkpoint_sha256": record["checkpoint"]["sha256"],
            "permit": record["permit"], **recovery_summary(record),
            "dispatch": False}


def cold_receipt(staging, file_id, registration, request_id):
    """Read the exact saved private record from a new install without claiming a target."""
    record = read_record(staging, file_id, registration)
    saved = open_snapshot(record["checkpoint"])
    command = saved["calls"].get(request_id, {})
    status = ("witnessed_incomplete" if record["request_id"] == request_id and record["phase"] != "ready"
              else "not_found")
    if command:
        status = "incomplete" if "ok" not in command else ("completed" if command["ok"] else "failed")
    evidence = dict(command.get("evidence", {}))
    if (record.get("cart_recovery_ending") or {}).get("request_id") == request_id:
        evidence.update(recorded_status="owner_accepted_cart", historical_dispatch="unknown",
                        readback="empty_unreserved_ordinary_cart", writes_enabled=False)
    if command.get("operation") == "checkout" and command.get("action") == "reconcile_native":
        linked = record.get("linked_orders", {}).get(request_id)
        if linked is None and record["phase"] == "linked_order" and record["request_id"] == request_id:
            linked = saved["transactions"][dots_meny_checkout.STATE_KEY]["order_id"]
        if linked is not None:
            evidence.update(linked_order_id=linked, independent_receipt_verified=evidence.get("verified_order_id") == linked)
    from clients.dots_meny_upgrade import receipt_builds
    return {"ok": True, "version": record["version"], **receipt_builds(record, request_id, status != "not_found"),
            "request_id": request_id, "command_status": status, "operation": command.get("operation"),
            "action": command.get("action"), "evidence": evidence,
            "observation_scope": "historical", "dispatch": False}


def execute(root, action, value, reader, native):
    root = dots.existing_root(root)
    if action == "library-bind":
        with file_lock(root / ".native-library.lock"):
            return {"ok": True, "result": enroll(root, value, native)}
    identity = {"library_file_id", "registration"}
    recovering = action == "library-reconcile"
    fields = identity | ({"command"} if action == "library-call" or recovering else set())
    if recovering:
        fields |= {"original_request_id", "original_executor_stopped"}
    allowed = fields | ({"original_executor_stopped"} if action == "library-finish" else set())
    if action == "library-call":
        allowed.add("retry_stopped_checkout")
    dots.object_fields(value, allowed, fields)
    marker = binding(root, value["library_file_id"], value["registration"])
    if marker != _json(_read_file(root / MARKER, 4096)):
        raise ValueError("the original MENY registration or household is missing")
    with file_lock(root / ".native-library.lock"):
        record = read_record(root, marker["file"], marker["registration"])
        if any(record.get(k) != v for k, v in marker.items()):
            raise ValueError("the private journal belongs to another native MENY household")
        if action == "library-inspect":
            return {"ok": True, "result": summary(record)}
        journal = Journal(root, record)
        if "retry_stopped_checkout" in value:
            dots_meny_checkout_retry.retry_input(value["retry_stopped_checkout"])
            journal.stopped_checkout = value["retry_stopped_checkout"]
        if action == "library-finish":
            # Only seal an actual ending of the exact already witnessed command.
            # No native call, browser request or payment permission can be emitted here.
            if record["phase"] == "ready":
                return {"ok": True, "result": summary(record)}
            return finish_recorded_command(journal, native, value.get("original_executor_stopped") is True)
        command = value["command"]
        dots.object_fields(command, {"request_id", "request"}, {"request_id", "request"})
        identifier = command["request_id"]
        if not isinstance(identifier, str) or str(uuid.UUID(identifier)) != identifier:
            raise ValueError("a canonical new native command UUID is required")
        request = command["request"]
        if not isinstance(request, dict) or request.get("operation") not in STORE_OPERATIONS:
            raise ValueError("the private register covers dedicated native MENY shopping commands")
        if ((len(open_snapshot(record["checkpoint"])["calls"]) >= MAX_COMMANDS - RESERVED_COMMANDS
             or len(record["checkpoint"]["gzip"]) > library.LIMIT // 2)
                and not (request.get("operation") == "orders" and request.get("action", "").startswith("cancel_"))
                and (request.get("operation"), request.get("action")) not in RECOVERY):
            raise ValueError("remaining journal capacity is reserved for cancellation and recovery")
        current = snapshot(root)
        if recovering:
            authorize_recovery(root, record, value, request, open_snapshot(current))
            journal.recovery_checkpoint = current["sha256"]
        elif record["phase"] != "ready" or record["checkpoint"]["sha256"] != current["sha256"]:
            raise ValueError("the latest private MENY checkpoint must match the original idle command journal")
        if os.path.lexists(root / "calls" / identifier):
            raise ValueError("the latest private MENY journal requires a new command UUID")
        reader.journal = journal
        result = native.command(root, command, reader)
        journal.finish()
        return {**result, "library_version": journal.record["version"]}


def authorize_cart_recovery(root, record, original, request, before, current):
    """Bind the pending native batch to this interrupted command or its original recovery read."""
    from clients.dots_session import CART_PROJECTION_FIELDS, cart_dispatch_digest, cart_dispatch_frame, cart_dispatch_status
    from menu_planning import digest as cart_request_digest

    transactions = current["transactions"]
    pending = transactions.get("pending_cart_change") or {}
    if not request.get("operation_id") or request["operation_id"] != pending.get("operation_id"):
        raise ValueError("use the original pending cart operation")
    cart_write = original.get("action") in {"ensure", "clear"}
    previous = before["transactions"]
    # The native writer installs protocol 1 just before it creates its first batch.
    protocol = previous.get("native_cart_dispatch_protocol", 1 if cart_write else None)
    if transactions.get("native_cart_dispatch_protocol") != protocol:
        raise ValueError("the original native cart dispatch protocol changed")
    config = transactions["native_config_sha256"]
    state = root / "state"
    batch = cart_dispatch_digest(config, pending)
    prior = previous.get("pending_cart_change")
    witnessed = cart_dispatch_digest(config, prior) if prior else None
    if pending.get("dispatch_finished") and cart_dispatch_status(state, config, pending) != "host_acknowledged":
        raise ValueError("the cart batch is missing its original native acknowledgement")
    permit = record["permit"]
    if not cart_write:
        if (original.get("action") not in {"reconcile_change", "accept_current"} or permit is not None
                or witnessed != batch or original.get("operation_id", request["operation_id"]) != request["operation_id"]):
            raise ValueError("reconcile only the cart batch already witnessed for the original read")
        return

    _, frame = cart_dispatch_frame(state, config, pending)
    request_digest = cart_request_digest({key: val for key, val in original.items()
                                          if key not in CART_PROJECTION_FIELDS and not key.startswith("_")})
    if not frame or frame["command_id"] != record["request_id"] or pending.get("request_digest") != request_digest:
        raise ValueError("the pending cart batch does not belong to the original command")
    if batch != witnessed and "ack.json" in current["cart_dispatch"].get(batch, {}):
        raise ValueError("a cart batch without its private permit cannot have an acknowledgement")
    if permit is None:
        if prior or batch in before["cart_dispatch"]:
            raise ValueError("an earlier cart batch cannot stand in for the interrupted command")
        return

    original_frame = before["cart_dispatch"].get(witnessed, {}).get("frame.json", {})
    if (permit.get("effect") != "cart_write" or permit.get("operation") != "manipulate_cart"
            or permit.get("command_id") != record["request_id"] or not original_frame
            or any(original_frame.get(k) != permit.get(k) for k in ("command_id", "call_id", "expires_at"))):
        raise ValueError("the private cart permit does not identify the original batch")
    # The native command can prepare its next two-click batch before publishing its permit.
    if batch != witnessed and (batch in before["cart_dispatch"] or pending["before"] != prior["expected"]
                               or cart_dispatch_status(state, config, prior) != "host_acknowledged"):
        raise ValueError("an earlier cart batch cannot stand in for the interrupted command")


def authorize_recovery(root, record, value, request, current):
    """Allow one strictly observational native recovery of the same pending attempt."""
    if (value["original_executor_stopped"] is not True or record["phase"] == "ready"
            or value["original_request_id"] != record["request_id"]
            or (request.get("operation"), request.get("action")) not in RECOVERY):
        raise ValueError("read-only recovery requires the exact stopped original MENY command")
    permit = record["permit"]
    if permit is not None and dots.timestamp(permit["expires_at"]) >= datetime.now(timezone.utc):
        raise ValueError("wait until the original witnessed MENY permit expired")
    intent_path = root / "calls" / record["request_id"] / "intent.json"
    if (record.get("previous_request_id") and record["phase"] == "command" and permit is None
            and not os.path.lexists(intent_path)):
        # A stopped, read-only recovery can lose its process just after claiming
        # the file. Continue its exact read with a fresh UUID and a new CAS.
        before = open_snapshot(record["checkpoint"])
        calls = dict(current["calls"])
        empty = calls.pop(record["request_id"], {})
        same_read = {"request_id": record["request_id"], "request": request}
        if (empty or {**current, "calls": calls} != before
                or dots.digest(dots.encoded(same_read)) != record["input_sha256"]):
            raise ValueError("retain the original interrupted reconciliation")
        return
    original = _json(_read_file(intent_path, 65536))["input"]
    if (dots.digest(dots.encoded(original)) != record["input_sha256"]
            or request["operation"] != original["request"]["operation"]):
        raise ValueError("the requested recovery differs from the original operation")
    before = open_snapshot(record["checkpoint"])
    if (current["config_sha256"] != before["config_sha256"]
            or set(current["calls"]) != set(before["calls"]) | {record["request_id"]}
            or any(current["calls"][key] != item for key, item in before["calls"].items()
                   if key != record["request_id"])):
        raise ValueError("another command or binding differs from the original interrupted MENY household")
    for operation, proof in before["cart_dispatch"].items():
        if any(current["cart_dispatch"].get(operation, {}).get(key) != val for key, val in proof.items()):
            raise ValueError("an original native cart dispatch record is missing or changed")
    transactions = current["transactions"]
    operation = request["operation"]
    if operation == "orders":
        changing = ({"order_change", "pending_checkout", dots_meny_edit.STATE_KEY} if request["action"] == "change_reconcile"
                    else {"pending_cancellation", dots_meny_cancellation.FRAME_KEY})
    else:
        changing = {"delivery": {dots_meny_delivery.STATE_KEY}, "checkout": {"pending_checkout", dots_meny_checkout.STATE_KEY},
                    "cart": {"pending_cart_change", "native_cart_dispatch_protocol"}}[operation]
    if ({k: v for k, v in transactions.items() if k not in changing}
            != {k: v for k, v in before["transactions"].items() if k not in changing}):
        raise ValueError("an unrelated MENY transaction changed during the interrupted command")
    if request["operation"] == "cart":
        authorize_cart_recovery(root, record, original["request"], request, before, current)
    else:
        id_fields = {"delivery": ("review_id", "review_digest"), "checkout": ("checkout_id",),
                     "orders": ("edit_id",) if request["action"] == "change_reconcile" else ("order_id", "confirmation_id")}
        for key in id_fields[request["operation"]]:
            if not request.get(key) or original["request"].get(key) != request[key]:
                raise ValueError("reconcile only the witnessed MENY attempt")
        state_key = {"checkout": dots_meny_checkout.STATE_KEY, "delivery": dots_meny_delivery.STATE_KEY,
                     "orders": dots_meny_edit.STATE_KEY if "edit_id" in request else "pending_cancellation"}
        original_state = transactions.get(state_key[request["operation"]]) or {}
        identity = id_fields[request["operation"]][0]
        if original_state.get(identity) != request[identity]:
            raise ValueError("the local MENY state no longer contains that original attempt")
        prior = before["transactions"].get(state_key[request["operation"]]) or {}
        if any(original_state.get(key) != prior[key] for key in ("order_id", "confirmation_observed_at") if key in prior):
            raise ValueError("the original MENY order is missing from this copy")
        if request["operation"] == "delivery" and prior.get("call_id"):
            if (any(original_state.get(key) != prior[key] for key in ("dispatch_command_id", "call_id", "dispatch_expires_at"))
                    or original_state.get("status") == "delivery_review"):
                raise ValueError("the original issued delivery permit is absent from this copy")
            if prior.get("review", {}).get("renewal"):
                saved_hold = prior.get("renewal_hold_observation")
                local_hold = original_state.get("renewal_hold_observation")
                if (any(original_state.get(k) != prior.get(k) for k in ("review", "review_digest", "binding", "browser_binding_sha256", "dispatch_emitted_at"))
                        or prior.get("status") == "dispatched" and original_state.get("acknowledged_at") != prior.get("acknowledged_at")
                        or saved_hold is not None and (saved_hold != record.get("delivery_hold_evidence")
                                                       or local_hold is not None and local_hold != saved_hold)):
                    raise ValueError("the witnessed MENY renewal, original acknowledgement or hold observation differs from this copy")
        if request["action"] == "cancel_reconcile":
            witnessed = before["transactions"].get(dots_meny_cancellation.FRAME_KEY) or {}
            current_frame = transactions.get(dots_meny_cancellation.FRAME_KEY) or {}
            if any(current_frame.get(key) != val for key, val in witnessed.items()):
                raise ValueError("the original issued cancellation permit is absent from this copy")
        for stage in ("merchant", "phone"):
            call_id = (prior.get(stage) or {}).get("call_id")
            if call_id and (original_state.get(stage) or {}).get("call_id") != call_id:
                raise ValueError("the original issued payment permit is absent from this copy")


def original_edit_draft(root, native, record, request, previous, current):
    """Recognize only the local draft created by the stopped, read-only change_begin."""
    before = previous["transactions"]
    purchase = before.get(dots_meny_checkout.STATE_KEY) or {}
    order = record.get("verified_order")
    if (purchase.get("status") != "checkout_confirmed" or not order
            or order != {"order_id": request["order_id"], "checkout_id": purchase["checkout_id"]}
            or purchase.get("order_id") != request["order_id"] or dots_meny_edit.active(before)
            or any(before.get(key) for key in dots_meny_delivery.ORDINARY)
            or (before.get(dots_meny_delivery.STATE_KEY) or {}).get("status") in dots_meny_delivery.PENDING
            or any(stage.startswith("orders_") for stage in record["spent"])):
        return False
    draft = current["transactions"].get(dots_meny_edit.STATE_KEY) or {}
    original = draft.get("original") or {}
    quote = purchase["quote"]
    if (not dots_meny_edit.fingerprint(original.get("edit_code_sha256"))
            or not isinstance(original.get("cutoff_at"), str)
            or not dots.timestamp(purchase["order_observed_at"]) < dots.timestamp(original["cutoff_at"])
            < dots.timestamp(quote["delivery"]["start_at"])):
        return False
    kind, change = dots_meny_edit.requested_change(request)
    receipt = {"order_id": order["order_id"], "edit_code_sha256": original["edit_code_sha256"],
               "cutoff_at": original["cutoff_at"], "address_sha256": quote["address_sha256"],
               "slot_ref": quote["delivery"]["slot_ref"], "reservation_ore": quote["reservation_ore"],
               "items": {key: {"identity": key, "quantity": item["quantity"]} for key, item in quote["items"].items()},
               "product_subtotal_ore": (quote["price_breakdown"]["product_subtotal_ore"]
                                        if original.get("product_subtotal_ore") is not None else None)}
    expected = {"status": "edit_draft", "edit_id": record["request_id"], "original": receipt, kind: change,
                "account": purchase["account"], "tab": purchase["tab"]}
    if (dots.encoded(draft) != dots.encoded(expected) or "order_change" not in current["transactions"]
            or current["transactions"].get("order_change") != dots_meny_edit.order_fence(expected)):
        return False
    # Reconstruct the original StateStore file in memory. Every other field,
    # including unprojected state, must match the previously witnessed bytes.
    config = _read_file(root / "config.json", native.MAX_LINE)
    _, state, active = native.load_bound_state(root, config, native.configuration(_json(config)))
    if active["browser_binding"] != {**purchase["account"], "tab_id": purchase["tab"]}:
        return False
    for key in (dots_meny_edit.STATE_KEY, "order_change"):
        if key in before:
            state[key] = before[key]
        else:
            state.pop(key, None)
    data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    return dots.digest(data) == previous["state_sha256"]


def require_sealed_renewal(root, record, request):
    saved = open_snapshot(record["checkpoint"])
    review = saved["transactions"].get(dots_meny_delivery.STATE_KEY) or {}
    if review.get("status") != "delivery_review" or not review["review"].get("renewal"):
        return
    identifier = review["review_id"]
    intent = {"config_sha256": saved["config_sha256"], "input": {"request_id": identifier, "request": {
        "operation": "delivery", "action": "prepare", "renew_selected": True, "slot_ref": review["review"]["window"]["slot_ref"]}}}
    entry = saved["calls"].get(identifier, {})
    if (request.get("review_id") != identifier or request.get("review_digest") != review["review_digest"]
            or entry.get("ok") is not True or entry.get("intent_sha256") != dots.digest(dots.encoded(intent))):
        raise ValueError("prepare a fresh, successfully sealed MENY delivery renewal review before selection")
    raw = _read_file(root / "calls" / identifier / "result.json", 8 * 1024 * 1024)
    output = _json(raw)
    seal = output.pop("native_library_ending", {})
    if (dots.digest(raw) != entry.get("result_sha256") or seal.get("registration") != record["registration"]
            or seal.get("request_id") != identifier or seal.get("result_sha256") != dots.digest(dots.encoded(output))
            or dots.encoded(output) != dots.encoded({"ok": True, "result": dots_meny_delivery.view(review)})):
        raise ValueError("the native MENY delivery renewal review has no matching original private ending")


def interrupted_delivery_review(root, native, record, request, entry, previous, current):
    key = dots_meny_delivery.STATE_KEY
    review = current["transactions"].get(key) or {}
    body = review.get("review") or {}
    slot = body.get("window", {}).get("slot_ref")
    identifier = record["request_id"]
    expected = {"operation": "delivery", "action": "prepare", "slot_ref": slot, "renew_selected": True}
    envelope = {"request_id": identifier, "request": expected}
    digest = dots.digest(dots.encoded({"config_sha256": current["config_sha256"], "input": envelope}))
    if (dots.encoded(request) != dots.encoded(expected)
            or entry != {"operation": "delivery", "action": "prepare", "intent_sha256": digest}
            or not isinstance(slot, str) or not body.get("renewal") or review.get("review_id") != identifier
            or set(review) != {"status", "review_id", "review", "binding", "browser_binding_sha256", "review_digest", "expires_at"}
            or review["status"] != "delivery_review" or review["binding"].get("selected") != slot
            or (previous["transactions"].get(key) or {}).get("status") in dots_meny_delivery.PENDING
            or any(previous["transactions"].get(k) for k in dots_meny_delivery.ORDINARY)):
        return False
    config = _read_file(root / "config.json", native.MAX_LINE)
    _, state, active = native.load_bound_state(root, config, native.configuration(_json(config)))
    binding = active["browser_binding"]
    signed = {"review_id": identifier, "browser": binding, "review": body, "binding": review["binding"]}
    if (review["browser_binding_sha256"] != dots.digest(dots.encoded(binding))
            or review["review_digest"] != dots.digest(dots.encoded(signed))):
        return False
    try:
        witnessed = _json(_read_file(root / "calls" / identifier / "delivery-review.json", 4096))
    except FileNotFoundError:
        return False
    if witnessed != dots_meny_checkout_retry.review_witness(record, review):
        return False
    # Verify every original StateStore byte, including fields outside the archived transaction projection.
    for checkpoint in (current, previous):
        if key in checkpoint["transactions"]:
            state[key] = checkpoint["transactions"][key]
        else:
            state.pop(key, None)
        data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        if dots.digest(data) != checkpoint["state_sha256"]:
            return False
    return True


def finish_recorded_command(journal, native, stopped):
    record = journal.record
    identifier = record["request_id"]
    if record["phase"] == "command" and not os.path.lexists(journal.root / "calls" / identifier / "intent.json"):
        # The first externally published claim precedes creation of the intent.
        # No browser permit could precede it. CAS also fences a delayed worker.
        current = open_snapshot(snapshot(journal.root))
        empty = current["calls"].pop(identifier, {})
        if record.get("previous_request_id") or empty or current != open_snapshot(record["checkpoint"]):
            raise ValueError("retain the original interrupted reconciliation")
        journal.publish("ready")
        return {"ok": True, "result": summary(journal.record)}
    receipt = native.command_receipt(journal.root, {"request_id": identifier})
    if stopped and record["phase"] == "command" and record["permit"] is None and receipt.get("status") == "incomplete":
        with file_lock(journal.root / "command.lock"):
            previous = open_snapshot(record["checkpoint"])
            current = open_snapshot(snapshot(journal.root))
            active = current["calls"].pop(identifier, {})
            action = (active.get("operation"), active.get("action"))
            unchanged_preparation = (action in {
                ("orders", "cancel_prepare"), ("orders", "change_begin"), ("checkout", "prepare_native"),
                ("delivery", "prepare")} and current["state_sha256"] == previous["state_sha256"])
            if (not record.get("previous_request_id")
                    and active.get("intent_sha256") and not active.get("result_sha256")
                    and current["calls"] == previous["calls"]
                    and current["config_sha256"] == previous["config_sha256"]
                    and current["cart_dispatch"] == previous["cart_dispatch"]):
                intent = _json(_read_file(journal.root / "calls" / identifier / "intent.json", 65536))
                from clients.dots_meny_upgrade import interrupted_acceptance
                if dots.digest(dots.encoded(intent["input"])) == record["input_sha256"]:
                    request = intent["input"]["request"]
                    fields = {}
                    if (not unchanged_preparation and dots_meny_checkout_retry.incomplete_review(active, current["config_sha256"], identifier)
                            and dots_meny_checkout_retry.interrupted_review(journal.root, native, record, request, previous, current)):
                        fields["checkout_retry"] = {**record["checkout_retry"], "incomplete_review": identifier}
                    elif not ((action in READ_ONLY_COMMANDS or unchanged_preparation) and current["transactions"] == previous["transactions"]
                              or action == ("delivery", "prepare") and interrupted_delivery_review(
                                  journal.root, native, record, request, active, previous, current)
                              or action == ("orders", "change_begin") and original_edit_draft(journal.root, native, record, request, previous, current)
                              or action == ("cart", "accept_current") and interrupted_acceptance(journal.root, record, request, previous, current)):
                        raise ValueError("the original command has no verified ending; retain its private MENY journal")
                    journal.publish("ready", **fields)
                    return {"ok": True, "result": summary(journal.record)}
    if receipt.get("status") not in {"completed", "failed"}:
        raise ValueError("the original command has no verified ending; retain its private MENY journal")
    journal.finish()
    return {"ok": True, "result": summary(journal.record)}

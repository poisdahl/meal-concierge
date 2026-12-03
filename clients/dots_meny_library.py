"""Fence one private native MENY household with the Dot's versioned Library file."""
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import gzip
import io
import os
import re
import secrets
import sys
import time
import uuid

from clients import dots, dots_meny_cancellation, dots_meny_checkout, dots_meny_delivery, dots_meny_edit
import hosted_oda_library as library
from on_demand import _json, _read_file
from runtime_ownership import file_lock


SEED = b"Meal Concierge native MENY journal v1"
MARKER = "native-meny-library.json"
FORMAT = "meal-concierge-native-meny-v1"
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
                      ("catalog", "recipes"), ("delivery", "list"), ("native_cart_policy", "show"), ("setup", "show")}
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
    state_bytes = _read_file(state_dir / "state.json", 8 * 1024 * 1024)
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
    if (not isinstance(record, dict) or record.get("format") != FORMAT
            or record.get("file") != file_id or record.get("registration") != registration
            or type(record.get("version")) is not int or record["version"] != version
            or record.get("phase") not in {"ready", "command", "permit", "linked_order"}
            or not HEX.fullmatch(str(record.get("publication", "")))):
        raise ValueError("read the latest enrolled MENY journal from its original private file")
    digest = record.pop("record_sha256", None)
    if digest != dots.digest(dots.encoded(record)):
        raise ValueError("the private native MENY record does not match its publication digest")
    if (not HEX.fullmatch(str(record.get("owner", "")))
            or not UUID.fullmatch(str(record.get("setup_request_id", "")))
            or (record.get("request_id") is None and (record["phase"] != "ready" or version != 1))
            or (record.get("request_id") is not None and not UUID.fullmatch(str(record["request_id"])))
            or "permit" not in record or not isinstance(record.get("spent"), dict)):
        raise ValueError("the private MENY command record is incomplete")
    for stage, item in record["spent"].items():
        if (stage not in {"checkout_merchant_submission", "orders_merchant_submission", "checkout_vipps_phone_request",
                          "orders_vipps_phone_request", "orders_order_cancellation"}
                or not isinstance(item, dict) or set(item) != {"request_id", "call_id"}
                or not all(UUID.fullmatch(str(v)) for v in item.values())):
            raise ValueError("invalid consumed MENY test permission")
    library.build_identity({**record["build"], "source_modified": False})
    open_snapshot(record["checkpoint"])
    return record


class Journal:
    def __init__(self, root, record):
        self.root = root
        self.record = record
        self.recovery_checkpoint = None

    def start(self, command):
        if (self.recovery_checkpoint or self.record["checkpoint"]["sha256"]) != snapshot(self.root)["sha256"]:
            raise ValueError("the local MENY journal changed before its command lock was acquired")
        request = command["request"]
        action = (request["operation"], request.get("action"))
        if action in UNMETERED_HANDOFFS:
            raise ValueError("use the original witnessed merchant or wallet stage for a private handoff")
        if STAGES.get(action) in self.record["spent"]:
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
                     previous_request_id=self.record["request_id"] if self.recovery_checkpoint else None, permit=None)

    def publish(self, phase, **fields):
        previous = self.record
        candidate = {**previous, **fields, "version": previous["version"] + 1, "phase": phase,
                     "publication": secrets.token_hex(32), "checkpoint": snapshot(self.root)}
        candidate_bytes = dots.encoded({**candidate, "record_sha256": dots.digest(dots.encoded(candidate))})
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
        self.record = candidate

    def before_frame(self, frame, deadline):
        if self.recovery_checkpoint and frame["effect"] != "read":
            raise ValueError("original MENY reconciliation cannot issue any store permit")
        if frame["operation"] == "read_meny_checkout_receipt":
            self.publish("linked_order")
            return
        if frame["effect"] in READS:
            return
        permit = {key: frame[key] for key in ("operation", "effect", "command_id", "call_id", "expires_at")}
        permit["frame_sha256"] = dots.digest(dots.encoded(frame))
        spent = self.record["spent"].copy()
        stage = None
        if frame["effect"] in {"merchant_submission", "vipps_phone_request", "order_cancellation"}:
            command = _json(_read_file(self.root / "calls" / frame["command_id"] / "intent.json", 65536))
            stage = command["input"]["request"]["operation"] + "_" + frame["effect"]
        if stage is not None:
            if stage in spent:
                raise ValueError("this single-order MENY trial already issued that store or wallet stage")
            spent[stage] = {"request_id": frame["command_id"], "call_id": frame["call_id"]}
        self.publish("permit", permit=permit, spent=spent)
        if time.monotonic() >= deadline or datetime.now(timezone.utc) >= dots.timestamp(frame["expires_at"]):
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
        self.publish("ready", verified_order=order)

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
                                      "request_id": None, "permit": None, "spent": {}})
            journal.publish("ready")
            return summary(journal.record)
        record = read_record(root, marker["file"], marker["registration"])
        if any(record.get(k) != v for k, v in marker.items()) or record.get("setup_request_id") != setup_id:
            raise ValueError("the original private MENY registration differs")
        return summary(record)


def summary(record):
    return {"status": "private_native_journal", "phase": record["phase"], "version": record["version"],
            "request_id": record["request_id"], "checkpoint_sha256": record["checkpoint"]["sha256"],
            "permit": record["permit"],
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
    if (record["phase"] == "linked_order" and record["request_id"] == request_id
            and command.get("operation") == "checkout" and command.get("action") == "reconcile_native"):
        checkout = saved["transactions"][dots_meny_checkout.STATE_KEY]
        evidence.update(linked_order_id=checkout["order_id"], independent_receipt_verified=False)
    return {"ok": True, "version": record["version"], "issuing_build": record["build"]["source_commit"],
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


def authorize_recovery(root, record, value, request, current):
    """Allow one strictly observational native recovery of the same pending attempt."""
    if (value["original_executor_stopped"] is not True or record["phase"] == "ready"
            or value["original_request_id"] != record["request_id"]
            or (request.get("operation"), request.get("action")) not in RECOVERY):
        raise ValueError("read-only recovery requires the exact stopped original MENY command")
    permit = record["permit"]
    if permit is not None and dots.timestamp(permit["expires_at"]) >= datetime.now(timezone.utc):
        raise ValueError("wait until the original witnessed MENY permit expired")
    original = _json(_read_file(root / "calls" / record["request_id"] / "intent.json", 65536))["input"]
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
    if request["operation"] == "cart":
        pending = transactions.get("pending_cart_change") or {}
        if not request.get("operation_id") or request["operation_id"] != pending.get("operation_id"):
            raise ValueError("use the original pending cart operation")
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
        for stage in ("merchant", "phone"):
            call_id = (prior.get(stage) or {}).get("call_id")
            if call_id and (original_state.get(stage) or {}).get("call_id") != call_id:
                raise ValueError("the original issued payment permit is absent from this copy")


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
            if ((active.get("operation"), active.get("action")) in READ_ONLY_COMMANDS
                    and active.get("intent_sha256") and not active.get("result_sha256")
                    and current["calls"] == previous["calls"]
                    and current["config_sha256"] == previous["config_sha256"]
                    and current["transactions"] == previous["transactions"]
                    and current["cart_dispatch"] == previous["cart_dispatch"]):
                intent = _json(_read_file(journal.root / "calls" / identifier / "intent.json", 65536))
                if dots.digest(dots.encoded(intent["input"])) == record["input_sha256"]:
                    journal.publish("ready")
                    return {"ok": True, "result": summary(journal.record)}
    if receipt.get("status") not in {"completed", "failed"}:
        raise ValueError("the original command has no verified ending; retain its private MENY journal")
    journal.finish()
    return {"ok": True, "result": summary(journal.record)}

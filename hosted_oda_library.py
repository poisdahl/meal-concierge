"""One-unit Oda cart tests with the owner's versioned ChatGPT Library file."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import tempfile
import time

import hosted_oda
import hosted_oda_cart as cart
from install import write_json
from on_demand import _json, _read_file, _sync_directory


SEED = "Meal Concierge Oda cart register v1"
FILE_ID = re.compile(r"libfile_[A-Za-z0-9_-]{1,180}")
ENDED = {"aborted", "restored", "reconciled_empty"}
SIMPLE_ACTIONS = {"add", "remove", "retry_read", "abort", "recheck"}
# Keep room to finish or retire an active operation even when history is full.
MAX_ARCHIVED = 128


# The authenticated, private Library object is the authority. The registration
# is a public-format instance identifier, never an account credential or key.
HEX = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"0|[1-9][0-9]{0,14}")
HANDSHAKE_SECONDS = 180
LIMIT = 512 * 1024
PORTABLE_BUILD = ("source_commit", "source_sha256", "dependencies_sha256", "python", "interface_version")


def valid_program(program):
    return (isinstance(program, dict) and set(program) == set(PORTABLE_BUILD)
            and isinstance(program["source_commit"], str) and re.fullmatch(r"[0-9a-f]{40}", program["source_commit"])
            and all(isinstance(program[k], str) and HEX.fullmatch(program[k])
                    for k in ("source_sha256", "dependencies_sha256"))
            and isinstance(program["python"], str) and bool(program["python"])
            and type(program["interface_version"]) is int)


def build_identity(build):
    if (build.get("source_modified") is not False
            or not re.fullmatch(r"[0-9a-f]{40}", str(build.get("source_commit")))
            or any(not HEX.fullmatch(str(build.get(k)))
                   for k in ("source_sha256", "dependencies_sha256", "installed_runtime_sha256"))
            or not isinstance(build.get("python"), str) or not build["python"]
            or type(build.get("interface_version")) is not int):
        raise ValueError("use a clean published build with verified dependencies and runtime for the Library cart")
    return {key: build[key] for key in (*PORTABLE_BUILD, "installed_runtime_sha256")}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def exchange(frame, stdin, stdout):
    print(json.dumps({**frame, "dispatch": False}, allow_nan=False), file=stdout, flush=True)
    deadline = time.monotonic() + HANDSHAKE_SECONDS
    data = bytearray()
    while len(data) <= 4096:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stdin], [], [], remaining)[0]:
            raise ValueError("Library handshake timed out; inspect the original file")
        chunk = os.read(stdin.fileno(), min(4097 - len(data), 4096))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in data:
            if len(data) <= 4096 and data.index(10) == len(data) - 1:
                return _json(bytes(data))
            break
    raise ValueError("Library handshake requires one bounded complete reply")


def read_current(state, file_id, stdin, stdout, *, limit=LIMIT):
    with tempfile.TemporaryDirectory(prefix=".oda-library-read-", dir=state) as staging:
        path = Path(staging) / "current.txt"
        reply = exchange({"kind": "read_current_library_file", "library_file_id": file_id,
                          "download_path": str(path)}, stdin, stdout)
        cart.require_fields(reply, ("library_file_id", "version_id", "sha256"))
        revision = reply["version_id"]
        if reply["library_file_id"] != file_id or not isinstance(revision, str) or not VERSION.fullmatch(revision):
            raise ValueError("read the latest version of the original pinned Library file")
        data = _read_file(path, limit)
        if digest(data) != reply["sha256"]:
            raise ValueError("Library read did not match the downloaded bytes")
        return int(revision), data


def validate_record(record, journal):
    if record is None:
        return
    allowed_status = ENDED | cart.READBACK | cart.NEEDS_RECOVERY | {
        "reading_baseline", "baseline_verified", "checking_add", "checking_remove", "added"}
    required = {"operation_id", "owner", "plugin_id", "build", "product_id", "account", "status"}
    extra = {"frame", "recovery_read", "recovery_observation", "add_response",
             "remove_response", "withdrawn_before_release"}
    if (not isinstance(record, dict) or not required <= record.keys() <= (required | extra)
            or record["status"] not in allowed_status
            or record["owner"] != journal["file"] or record["account"] != journal["account"]
            or record["account"] is None or record["plugin_id"] != journal["connection"]
            or not cart.provider_id(record["product_id"])):
        raise ValueError("invalid one-product Library cart record")
    cart.verify_record(record)
    build_identity({**record["build"], "source_modified": False})
    status = record["status"]
    if "recovery_observation" in record:
        observation = record["recovery_observation"]
        cart.require_fields(observation, ("observed_at", "cart"))
        hosted_oda.response_time(observation["observed_at"])
        if observation["cart"] not in {"empty_unreserved", "single_test_unit_unreserved", "other_cart"}:
            raise ValueError("invalid Library recovery observation")
    if "withdrawn_before_release" in record:
        expired = record["withdrawn_before_release"]
        cart.require_fields(expired, ("frame_id", "expires_at"))
        if not re.fullmatch(r"[0-9a-f]{32}", str(expired["frame_id"])):
            raise ValueError("invalid unissued Library cart frame")
        hosted_oda.response_time(expired["expires_at"])
    add_received = status in {"added", "checking_remove", "awaiting_remove_response", "reconciled_empty",
                              "restored", *cart.READBACK, *cart.UNVERIFIED}
    remove_received = status in {"restored", "verify_remove", "remove_response_unverified"}
    for step, received, sign in (("add", add_received, 1), ("remove", remove_received, -1)):
        response = record.get(step + "_response")
        if received != (response is not None):
            raise ValueError("the Library cart phase disagrees with its original responses")
        if received:
            cart.require_fields(response, ("frame_id", "dispatched_at", "observed_at", "is_error",
                                          "arguments_sha256", "response_sha256", "invocation_sha256"))
            if (response["arguments_sha256"] != hosted_oda.arguments_digest(cart.mutation_arguments(record, sign))
                    or not HEX.fullmatch(str(response["response_sha256"]))
                    or type(response["is_error"]) is not bool
                    or (response["is_error"] and status != step + "_response_unverified")
                    or (response["invocation_sha256"] is not None and not HEX.fullmatch(str(response["invocation_sha256"])))
                    or not re.fullmatch(r"[0-9a-f]{32}", str(response["frame_id"]))
                    or hosted_oda.response_time(response["dispatched_at"]) > hosted_oda.response_time(response["observed_at"])):
                raise ValueError("invalid original Library cart response")
    for field in ("frame", "recovery_read"):
        frame = record.get(field)
        if frame is None:
            if field == "frame" and status in {"reading_baseline", "checking_add", "checking_remove", *cart.WRITE_PHASES}:
                raise ValueError("the original pending Library frame is missing")
            continue
        if (not isinstance(frame, dict) or frame.get("plugin_id") != record["plugin_id"]
                or not re.fullmatch(r"[0-9a-f]{32}", str(frame.get("frame_id")))):
            raise ValueError("invalid Library cart frame identity")
        base = ("frame_id", "plugin_id", "issued_at", "expires_at")
        if hosted_oda.response_time(frame["issued_at"]) >= hosted_oda.response_time(frame["expires_at"]):
            raise ValueError("invalid Library frame lifetime")
        if field == "frame" and status in cart.WRITE_PHASES:
            cart.require_fields(frame, (*base, "tool", "arguments"))
            if (frame.get("tool") != "manipulate_cart"
                    or frame.get("arguments") != cart.mutation_arguments(record, cart.WRITE_PHASES[status])):
                raise ValueError("the original one-unit Oda frame changed")
        else:
            cart.require_fields(frame, (*base, "tools"))
            if frame["tools"] != [{"tool": name, "arguments": {}} for name in cart.READ_TOOLS]:
                raise ValueError("invalid Library cart read frame")


def open_checkpoint(binding, version, data):
    if version == 0 or version < binding["version"]:
        raise ValueError("the Library register is missing or predates its last verified version")
    journal = _json(data)
    cart.require_fields(journal, ("file", "registration", "connection", "version", "attempt",
                                  "current", "history", "account", "retired"))
    if (journal["file"] != binding["file"] or journal["registration"] != binding["registration"]
            or journal["connection"] != binding["connection"] or type(journal["version"]) is not int
            or journal["version"] != version or type(journal["retired"]) is not bool
            or (binding["retired"] and not journal["retired"])
            or not isinstance(journal["history"], dict) or len(journal["history"]) > MAX_ARCHIVED):
        raise ValueError("the Library register belongs to a different registration, connection or revision")
    if (not isinstance(journal["attempt"], str) or not HEX.fullmatch(journal["attempt"])
            or (journal["account"] is not None and (not isinstance(journal["account"], str)
                                                     or not HEX.fullmatch(journal["account"])))
            or (version == binding["version"] and binding.get("digest") != digest(data))):
        raise ValueError("the Library checkpoint differs from the original verified revision")
    validate_record(journal["current"], journal)
    current = journal["current"]
    if current is None:
        empty_version = 2 if journal["retired"] else 1
        if journal["account"] is not None or journal["history"] or version != empty_version:
            raise ValueError("the Library register is missing its original cart operation")
    elif current["operation_id"] in journal["history"]:
        raise ValueError("the current Library operation is already archived")
    for operation, record in journal["history"].items():
        validate_record(record, journal)
        if not record or record["operation_id"] != operation or record["status"] not in ENDED:
            raise ValueError("invalid archived one-product Library cart operation")
    if journal["retired"] and current and current["status"] not in ENDED:
        raise ValueError("the retired Library register still contains an unfinished operation")
    return journal


def remember(state, binding, journal, data):
    binding.update(version=journal["version"], retired=journal["retired"], digest=digest(data))
    write_json(state / cart.LIBRARY_BINDING, binding)
    if binding["retired"]:
        # Older scratch-aware installers recognize the established marker name.
        (state / cart.GENERATION_NAME).unlink(missing_ok=True)
        _sync_directory(state)


def publish(state, binding, journal, version, stdin, stdout):
    journal.update(version=version + 1, attempt=secrets.token_hex(32))
    candidate = json.dumps(journal, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    replace_current(state, binding["file"], version, candidate, stdin, stdout)
    remember(state, binding, journal, candidate)


def replace_current(state, file_id, version, candidate, stdin, stdout, *, limit=LIMIT):
    """Conditionally publish on the private file, then verify the actual latest bytes."""
    if len(candidate) > limit:
        raise ValueError("the Library checkpoint exceeds the file limit")
    with tempfile.TemporaryDirectory(prefix=".library-write-", dir=state) as staging:
        path = Path(staging) / "checkpoint.txt"
        path.write_bytes(candidate)
        reply = exchange({"kind": "replace_library_file", "library_file_id": file_id,
                          "expected_current_version": version, "upload_path": str(path),
                          "bytes": len(candidate)}, stdin, stdout)
        if (not isinstance(reply, dict) or reply.get("status") != "succeeded"
                or reply.get("library_file_id") != file_id or type(reply.get("current_version_number")) is not int
                or reply["current_version_number"] != version + 1):
            raise ValueError("conditional Library publication was not confirmed; inspect the original file")
        published, actual = read_current(state, file_id, stdin, stdout, limit=limit)
        if published != version + 1 or actual != candidate:
            raise ValueError("the latest Library read did not match this process's publication")


def bind(state, file_id, registration, plugin, stdin, stdout):
    """Enroll a virgin file once or reattach its original registration after scratch loss."""
    if (not FILE_ID.fullmatch(file_id) or cart.in_dot_workspace(state)
            or os.path.lexists(state / cart.BINDING_NAME)
            or (registration is not None and not HEX.fullmatch(registration))):
        raise ValueError("use the authorized Library registration and a separate scratch Oda installation")
    path = state / cart.LIBRARY_BINDING
    marker = state / cart.GENERATION_NAME
    connection = digest(plugin.encode())
    if os.path.lexists(path):
        binding = cart.read_private(path)
        if "format" in binding:
            raise ValueError("reopen this household's original ordinary Library shopping registration")
        if binding["file"] != file_id or binding["connection"] != connection:
            raise ValueError("reopen this household's original pinned Library file and Oda connection")
        if registration is not None and binding["registration"] != registration and binding["version"] != 0:
            raise ValueError("reopen the original Library registration")
    else:
        if os.path.lexists(marker) and (registration is None or
                cart.read_private(marker) != {"library_registration": registration}):
            raise ValueError("the original cart binding is missing; recover the original registration")
        binding = {"file": file_id, "registration": registration or secrets.token_hex(32),
                   "connection": connection, "version": 0, "retired": False}
    version, data = read_current(state, file_id, stdin, stdout)
    if version == 0:
        if registration is not None or binding["version"] != 0 or data != SEED.encode():
            raise ValueError("verified original registration missing; never replace an existing cart register")
        journal = {**{k: binding[k] for k in ("file", "registration", "connection")},
                   "current": None, "history": {}, "account": None, "retired": False}
    else:
        if registration is None and not os.path.lexists(path):
            raise ValueError("the existing file requires its original registration receipt")
        if registration is not None:
            binding["registration"] = registration
        journal = open_checkpoint(binding, version, data)
    # Keep the registration across a lost enrollment acknowledgement. This older
    # marker also blocks incompatible maintenance before the first publication.
    write_json(path, binding)
    if not journal["retired"]:
        write_json(marker, {"library_registration": binding["registration"]})
    if version == 0:
        publish(state, binding, journal, version, stdin, stdout)
    else:
        remember(state, binding, journal, data)
    return {"ok": True, "status": "library_retired" if journal["retired"] else "library_bound",
            "library_file_id": file_id, "registration": binding["registration"],
            "library_version": binding["version"], "dispatch": False}


def advance(journal, operation, request, plugin, build, account_key):
    """Apply the existing cart protocol to one verified checkpoint in memory."""
    action = request.get("action")
    record = journal["current"]
    same = record is not None and record["operation_id"] == operation
    if action == "status":
        cart.require_fields(request, ("action",))
        original = record if same else journal["history"].get(operation)
        result = cart.status_view(original) if original else {"ok": False, "status": "not_found", "dispatch": False}
        return result, False
    if action == "retire":
        cart.require_fields(request, ("action",))
        if record and (not same or record["status"] not in ENDED):
            raise ValueError("settle the current Library cart operation before retiring its file")
        changed = not journal["retired"]
        journal["retired"] = True
        return {"ok": True, "status": "library_retired", "dispatch": False}, changed
    if journal["retired"]:
        raise ValueError("the original Library cart register was permanently retired")
    if action == "begin":
        cart.require_fields(request, ("action", "product_id", "isolated_new_cart", "authorized_addresses"))
        if not cart.provider_id(request["product_id"]) or request["isolated_new_cart"] is not True:
            raise ValueError("designate an isolated empty cart and one exact Oda product")
        account = cart.account_fingerprint(request["authorized_addresses"], account_key)
        if journal["account"] is not None and journal["account"] != account:
            raise ValueError("the Library file belongs to the originally designated Oda account and address")
        previous = record if same else journal["history"].get(operation)
        if previous is not None:
            if previous["product_id"] != request["product_id"]:
                raise ValueError("the operation already identifies a different product")
            return cart.status_view(previous), False
        if record is not None:
            if record["status"] not in ENDED:
                raise ValueError("the original cart operation still owns the Library file")
            if len(journal["history"]) >= MAX_ARCHIVED:
                raise ValueError("this register is full; retire it before replacing it")
            journal["history"][record["operation_id"]] = record
        journal["account"] = account
        record = {"operation_id": operation, "owner": journal["file"], "plugin_id": plugin, "build": build,
                  "product_id": request["product_id"], "account": account, "status": "reading_baseline"}
        record["frame"] = cart.frame(record)
        journal["current"] = record
    else:
        if (not same or record["plugin_id"] != plugin
                or any(record["build"].get(k) != build[k] for k in PORTABLE_BUILD)):
            raise ValueError("use the original active Library operation, Oda connection and program")
        if action in SIMPLE_ACTIONS:
            cart.require_fields(request, ("action",))
        elif action not in {"observe", "acknowledge", "observe_recovery"}:
            raise ValueError("the Library cart command only supports the reversible one-product flow")
        with ExitStack() as locks:
            cart.advance_cart(record, request, account_key, locks)
    result = cart.status_view(record)
    if action == "recheck":
        result["hosted_request"] = record["recovery_read"]
    elif "frame" in record and action != "observe_recovery":
        result["hosted_request"] = record["frame"]
        result["dispatch"] = action == "observe" and record["status"] in cart.WRITE_PHASES
    return result, True


def run(state, operation, request, plugin, build, stdin, stdout):
    if not isinstance(request, dict):
        raise ValueError("provide the original cart request")
    binding = cart.read_private(state / cart.LIBRARY_BINDING)
    if "format" in binding:
        raise ValueError("use the registered ordinary Library shopping command")
    connection = digest(plugin.encode())
    if binding["connection"] != connection:
        raise ValueError("use the original Library installation's attached Oda connection")
    version, data = read_current(state, binding["file"], stdin, stdout)
    journal = open_checkpoint(binding, version, data)
    build = build_identity(build)
    # Keep retailer address IDs and the attached plugin ID out of the Library file.
    if "plugin_id" in request:
        if request["plugin_id"] != plugin:
            raise ValueError("the observation belongs to another attached Oda connection")
        request = {**request, "plugin_id": connection}
    result, changed = advance(journal, operation, request, connection, build, binding["registration"])
    if changed:
        publish(state, binding, journal, version, stdin, stdout)
    else:
        remember(state, binding, journal, data)
    if result["dispatch"] and cart.now() >= hosted_oda.response_time(result["hosted_request"]["expires_at"]):
        # Only this process knows its Oda frame has never reached stdout. A
        # process reopening a pending frame cannot perform this transition.
        record = journal["current"]
        expired = record.pop("frame")
        record["withdrawn_before_release"] = {"frame_id": expired["frame_id"], "expires_at": expired["expires_at"]}
        record["status"] = "baseline_verified" if record["status"] == "awaiting_add_response" else "added"
        publish(state, binding, journal, version + 1, stdin, stdout)
        result = {**cart.status_view(record), "notice": "permit_expired_before_release"}
    if "hosted_request" in result:
        result["hosted_request"] = {**result["hosted_request"], "plugin_id": plugin}
    return {**result, "library_version": binding["version"], "library_retired": journal["retired"]}

"""Select an installed build on the original, still read-only MENY registration."""
from contextlib import ExitStack
import re
import time

from clients import dots, dots_meny_library as journal, dots_session as native
import hosted_oda_library as library
import install
from on_demand import _json, _read_file
from runtime_ownership import file_lock


COMMIT = re.compile(r"[0-9a-f]{40}")
RELEASE = re.compile(r"release-[0-9a-f]{32}")


def validate_transfer(record):
    transfer = record["program_transfer"]
    keys = {"from_build", "from_release", "to_release", "past_commits", "receipt_commits"}
    dots.object_fields(transfer, keys, keys)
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


def require_read_only(root, config, state, record):
    checkpoint = journal.snapshot(root)
    if checkpoint["sha256"] != record["checkpoint"]["sha256"]:
        raise ValueError("restore the exact current private MENY household before changing its program")
    saved = journal.open_snapshot(checkpoint)
    if (record["phase"] != "ready" or record["permit"] is not None or record["spent"] or record.get("verified_order")
            or record.get("linked_orders") or saved["cart_dispatch"] or config.get("allow_cart_writes")
            or native.cart_writes_enabled(config, state) or not native.native_household_idle(state)
            or state.get("version") != native.STATE_VERSION or not config.get("browser_binding")
            or any(state.get(key) for key in journal.STATE_KEYS - {"native_config_sha256", "native_cart_writes_enabled"})
            or any(state.get(key) for key in ("cart_change_receipts", "protected_results", "protected_requests",
                                               "native_meny_unknown_receipts", "native_cart_legacy_reset",
                                               native.TAB_REBIND, native.TAB_HISTORY))):
        raise ValueError("only the original idle MENY household before any store permission can change programs")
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
        raise ValueError("use the issuing MENY program for a household with store or configuration changes")
    return saved["calls"]


def select_current(root, pin_path, pin, selected, value):
    fields = {"library_file_id", "registration", "from_commit", "to_commit"}
    dots.object_fields(value, fields, fields)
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
        calls = require_read_only(root, config, state, record)
        if record["build"]["source_commit"] == old_commit:
            previous = record["build"]
            history = record.get("program_transfer", {})
            past = [*history.get("past_commits", []), old_commit]
            if (new_commit in past or pinned != previous or local != {**target, "build": previous}
                    or pin["release"] == selected["release"]
                    or history and history["to_release"] != pin["release"]):
                raise ValueError("use the original issuing MENY pin and a newly selected verified program")
            transfer = {"from_build": previous, "from_release": pin["release"], "to_release": selected["release"],
                        "past_commits": past, "receipt_commits": original_receipt_commits(root, record, calls)}
            private = journal.Journal(root, record)
            private.publish("ready", build=target["build"], program_transfer=transfer)
            record = private.record
        else:
            transfer = record.get("program_transfer", {})
            previous = transfer.get("from_build", {})
            if (record["build"] != target["build"] or previous.get("source_commit") != old_commit
                    or transfer.get("to_release") != selected["release"]
                    or not (pin == selected or (pinned == previous and pin["release"] == transfer.get("from_release")))
                    or local not in (target, {**target, "build": previous})):
                raise ValueError("resume the original verified MENY program transfer with its exact commits")
        # Publication invalidates the old executable before the first local replacement.
        # After either local failure, the same private transfer proves both intended local values.
        if local != target:
            install.write_json(path, target)
        if pin != selected:
            install.write_json(pin_path, selected)
        return {"status": "native_program_selected", "previous_source_commit": old_commit, "source_commit": new_commit,
                "version": record["version"], "dispatch": False}


def protocol(root, pin_path, pin, selected):
    with native.input_mode():
        native.emit({"kind": "core_ready", "input_max_bytes": native.MAX_LINE})
        try:
            value = native.Input().line(time.monotonic() + 60)
            result = select_current(root, pin_path, pin, selected, value)
        except (native.HouseholdError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            return {"kind": "core_result", "ok": False, "error": str(exc)}, 1
        return {"kind": "core_result", "ok": True, "result": result}, 0

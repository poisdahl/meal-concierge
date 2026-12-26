"""Portable, authenticated Mathem household in a versioned private ChatGPT Library file."""
from contextlib import ExitStack, closing
import base64
import gzip
import hmac
import io
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
from time import time as wall_time

from clients import dots, dots_session
import dots_mathem
from dots_mathem import library_marker as marker
import dots_mathem_rebind
import hosted_oda_library as library
from hosted_oda_library_cart import program_identity
from install import write_json
from on_demand import _json, _read_file, _sync_directory
from retail_mcp import RetailPreDispatchError
from runtime_ownership import file_lock


ACTIONS = ("library-bind", "library-call", "library-receipt", "library-upgrade", "library-recover")
SEED = "Meal Concierge private Mathem shopping register v1"
FORMAT = "meal-concierge-mathem-shopping-v1"
POINTER = "native-mathem-library.json"
STAGED_KEY = ".mathem-library-enrollment.key"
KEY_TEMP = ".mathem-library-key.tmp"
MAX_BUNDLE = 32 * 1024 * 1024
MAX_WIRE = 2 * MAX_BUNDLE
WRITE_HEADROOM = dots_mathem.MAX_LINE
MAX_ENTRIES = 8192
UUID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
CALL = re.compile(UUID + r"(?:\.receipt)?\.json")
ASSET = re.compile(r"([a-f0-9]{64})\.jpg")
CHECK = {"library_file_id", "version", "sha256"}
RESTORE_REGISTRATION = {
    "library_status": "restore_original_registration", "call_command": None,
    "next_action": dots_mathem.RESTORE_LIBRARY_REGISTRATION,
}


def workspace_registration(home):
    root = home / "native-mathem"
    anchor = home / "native-mathem-enrollment.json"
    try:
        if os.path.lexists(home) and dots_mathem.has_retained_library_key(dots.existing_root(home)):
            return RESTORE_REGISTRATION
        if not os.path.lexists(root):
            if os.path.lexists(home / ".native-mathem-prepared"):
                return {"workspace_status": "finish_enrollment", "call_command": "init"}
            if os.path.lexists(anchor):
                return {"workspace_status": "unavailable", "call_command": None}
            return {"workspace_status": "not_enrolled", "call_command": "init"}
        dots.existing_root(root)
        config = dots_mathem.configuration(dots_mathem.read_record(root / "config.json", 16384))
        if dots_mathem.read_record(anchor, 16384) != dots_session.target_owner(root, config):
            raise ValueError("Mathem enrollment changed")
        with ExitStack() as locks:
            registry = dots_session.native_ownership(locks, root, config, new=False, read_only=True)
            if os.path.lexists(marker(registry, config)):
                return RESTORE_REGISTRATION
        dots.existing_root(root / "calls")
        state = dots.existing_root(root / "state")
        for path in (root / "command.lock", state / "state.json", state / "recipes.sqlite3"):
            dots_session.regular(path)
    except (OSError, ValueError, TypeError, RuntimeError):
        return {"workspace_status": "unavailable", "call_command": None}
    return {"workspace_status": "registered", "enrolled": True, "call_command": "call"}


def read_binding(pointer):
    try:
        binding = dots_mathem.read_record(pointer, 16384)
        if (not library.valid_program(binding["program"]) or not library.FILE_ID.fullmatch(binding["file"])
                or not library.HEX.fullmatch(binding["key_sha256"])):
            raise ValueError
        if "checkpoint" in binding:
            floor = binding["checkpoint"]
            verify_floor(floor, floor)
            if floor["library_file_id"] != binding["file"]:
                raise ValueError
        return binding
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError(RESTORE_REGISTRATION["next_action"]) from None


def discovery(home, build=None):
    result = dots_mathem.discovery(home)
    result["actions"].extend(ACTIONS)
    result["library_seed"] = SEED
    result["enrolled"] = False
    pointer = home / POINTER
    if not os.path.lexists(pointer):
        result.update(workspace_registration(home))
        return result
    try:
        binding = read_binding(pointer)
        bound_key(home, binding)
    except (OSError, ValueError):
        return {**result, **RESTORE_REGISTRATION}
    if build is not None:
        try:
            matches = binding["program"] == program_identity(build)
        except ValueError:
            matches = False
        if not matches:
            return {**result, "library_status": "original_build_required", "call_command": None}
    if "checkpoint" not in binding:
        return {**result, "library_status": "finish_or_recover_enrollment", "call_command": "library-bind"}
    return {**result, "library_status": "registered", "enrolled": True, "call_command": "library-call"}


def b64(data):
    return base64.b64encode(data).decode("ascii")


def bounded_files(directory, pattern):
    if not os.path.lexists(directory):
        return
    for path in dots.existing_root(directory).iterdir():
        if not pattern.fullmatch(path.name):
            raise ValueError("unexpected Mathem receipt or recipe asset file")
        yield path


def database_bytes(path):
    dots_session.regular(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source, closing(sqlite3.connect(":memory:")) as copy:
        pages = source.execute("PRAGMA page_count").fetchone()[0]
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size > MAX_BUNDLE:
            raise ValueError("Mathem recipe bank exceeds portable storage capacity")
        source.backup(copy)
        return copy.serialize()


def capture(root, config):
    state = dots_mathem.checked_state(root, config)
    saved = _json(_read_file(state / "state.json", dots_mathem.MAX_STATE))
    bank = database_bytes(state / "recipes.sqlite3")
    size = len(dots.encoded(saved)) + len(bank)
    result = {"config": config, "state": saved, "bank": b64(bank), "assets": {}, "calls": {}}
    for label, directory, pattern in (("assets", state / "recipe-assets", ASSET), ("calls", root / "calls", CALL)):
        for path in bounded_files(directory, pattern):
            if len(result[label]) >= MAX_ENTRIES or size >= MAX_BUNDLE:
                raise ValueError("too many records for the private Mathem register")
            blob = _read_file(path, min(MAX_BUNDLE - size, dots_mathem.MAX_LINE))
            size += len(blob)
            if label == "assets" and library.digest(blob) != path.stem:
                raise ValueError("Mathem recipe asset digest changed")
            result[label][path.name] = b64(blob)
    if len(dots.encoded(result)) > MAX_BUNDLE:
        raise ValueError("Mathem household exceeds portable storage capacity")
    return result


def restore(root, journal):
    snap = journal["snapshot"]
    dots.object_fields(snap, {"config", "state", "bank", "assets", "calls"}, {"config", "state", "bank", "assets", "calls"})
    config = snap["config"]
    if snap["state"].get("provider") != "mathem" or snap["state"].get("dots_mathem_binding") != dots_mathem.digest(config):
        raise ValueError("the Mathem household connection differs from its saved state")
    state = root / "state"
    state.mkdir(mode=0o700)
    write_json(state / "state.json", snap["state"])
    (state / "recipes.sqlite3").write_bytes(base64.b64decode(snap["bank"], validate=True))
    for label, directory, pattern in (("calls", root / "calls", CALL), ("assets", state / "recipe-assets", ASSET)):
        directory.mkdir(mode=0o700)
        entries = snap[label]
        if not isinstance(entries, dict) or len(entries) > MAX_ENTRIES:
            raise ValueError("invalid private Mathem records")
        for name, value in entries.items():
            if not pattern.fullmatch(name):
                raise ValueError("invalid private Mathem record identifier")
            blob = base64.b64decode(value, validate=True)
            if label == "assets" and library.digest(blob) != Path(name).stem:
                raise ValueError("invalid private Mathem recipe asset digest")
            (directory / name).write_bytes(blob)
    return config


def envelope(file_id, program, version):
    return {"format": FORMAT, "file": file_id, "program": program, "version": version}


def seal(journal, key, header):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    content = dots.encoded(journal)
    if len(content) > MAX_BUNDLE:
        raise ValueError("the Mathem command exceeds the private Library record size")
    nonce = secrets.token_bytes(12)
    sealed = AESGCM(key).encrypt(nonce, gzip.compress(content, compresslevel=1, mtime=0), dots.encoded(header))
    return dots.encoded({**header, "nonce": nonce.hex(), "sealed": b64(sealed)})


def unseal(data, key, header):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    box = _json(data)
    if (not isinstance(box, dict) or box.keys() != header.keys() | {"nonce", "sealed"}
            or any(box[k] != v for k, v in header.items())):
        raise ValueError("reopen the original Mathem Library file, version and installed build")
    try:
        nonce = bytes.fromhex(box["nonce"])
        if len(nonce) != 12:
            raise ValueError
        packed = AESGCM(key).decrypt(nonce, base64.b64decode(box["sealed"], validate=True), dots.encoded(header))
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as archive:
            plain = archive.read(MAX_BUNDLE + 1)
        if len(plain) > MAX_BUNDLE:
            raise ValueError
        journal = _json(plain)
        if not {"snapshot", "pending"} <= set(journal) <= {"snapshot", "pending", "retired_programs"}:
            raise ValueError
        history = journal.get("retired_programs", [])
        if not isinstance(history, list) or any(not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
                                                for commit in history):
            raise ValueError
        return journal
    except (OSError, EOFError, ValueError, TypeError, InvalidTag):
        raise ValueError("Mathem registration or private Library content did not authenticate") from None


def checkpoint(file_id, version, data):
    return {"library_file_id": file_id, "version": version, "sha256": library.digest(data)}


def verify_floor(floor, current):
    if (not isinstance(floor, dict) or set(floor) != CHECK or floor["library_file_id"] != current["library_file_id"]
            or type(floor["version"]) is not int or floor["version"] < 1 or not isinstance(floor["sha256"], str)
            or not library.HEX.fullmatch(floor["sha256"]) or current["version"] < floor["version"]
            or current["version"] == floor["version"] and current["sha256"] != floor["sha256"]):
        raise ValueError("private Mathem Library file predates or differs from its verified checkpoint")


def read_key(path):
    path = Path(path)
    dots_session.regular(path)
    if not path.is_absolute() or path.resolve() != path or path.stat().st_mode & 0o077:
        raise ValueError("use the owner-only Mathem registration key file")
    raw = _read_file(path, 65).strip()
    if not re.fullmatch(rb"[a-f0-9]{64}", raw):
        raise ValueError("invalid private Mathem registration")
    return bytes.fromhex(raw.decode("ascii"))


def clear_key_temp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("the Mathem key temporary file must be a private owned regular file")
    path.unlink()
    _sync_directory(path.parent)


def publish_key(target, key):
    # The Library lock serializes this reserved name. Never truncate it: a lost
    # process may have already linked the same inode to the durable key name.
    temp = target.parent / KEY_TEMP
    if not os.path.lexists(target):
        clear_key_temp(temp)
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(key.hex().encode("ascii") + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, target, follow_symlinks=False)
    if not hmac.compare_digest(key, read_key(target)):
        raise ValueError("the existing Mathem recovery key differs")
    dots_session.sync_native_record(target)
    clear_key_temp(temp)
    return target


def retain_key(home, key):
    return publish_key(home / ("mathem-shopping-" + library.digest(key) + ".key"), key)


def key_path(home, binding):
    fingerprint = binding["key_sha256"]
    if not library.HEX.fullmatch(fingerprint):
        raise ValueError("invalid Mathem registration fingerprint")
    return home / ("mathem-shopping-" + fingerprint + ".key")


def bound_key(home, binding):
    path = key_path(home, binding)
    if "checkpoint" not in binding and not os.path.lexists(path):
        path = home / STAGED_KEY
    key = read_key(path)
    if library.digest(key) != binding["key_sha256"]:
        raise ValueError(dots_mathem.RESTORE_LIBRARY_REGISTRATION)
    return key


class Register:
    def __init__(self, home, binding, key, stdin, stdout, *, upgrade=False):
        self.home, self.binding, self.key = home, binding, key
        self.stdin, self.stdout = stdin, stdout
        self.file = binding["file"]
        self.version, data = library.read_current(home, self.file, stdin, stdout, limit=MAX_WIRE)
        self.current = checkpoint(self.file, self.version, data)
        if floor := binding.get("checkpoint"):
            verify_floor(floor, self.current)
        self.journal = None
        self.program = binding["program"]
        if self.version:
            if upgrade:
                self.program = _json(data)["program"]
            self.journal = unseal(data, key, envelope(self.file, self.program, self.version))
        elif data != SEED.encode():
            raise ValueError("enrollment requires the unchanged private Mathem seed file")

    def remember(self):
        self.binding["checkpoint"] = self.current
        write_json(self.home / POINTER, self.binding)

    def candidate(self):
        try:
            data = seal(self.journal, self.key, envelope(self.file, self.binding["program"], self.version + 1))
        except ImportError as exc:
            raise ValueError("Mathem Library needs the installed encryption runtime") from exc
        if len(data) > MAX_WIRE:
            raise ValueError("Mathem encrypted Library record exceeds the wire limit")
        return data

    def publish(self, candidate=None):
        version = self.version + 1
        data = self.candidate() if candidate is None else candidate
        library.replace_current(self.home, self.file, self.version, data, self.stdin, self.stdout, limit=MAX_WIRE)
        self.version = version
        self.current = checkpoint(self.file, version, data)
        self.remember()


def guarded(state):
    return dots_mathem.frame_live(state.get("dots_mathem_live_write")) or any(state.get(k) for k in (
        "pending_cart_change", "cart_plan", "pending_checkout", "managed_product_apply_fence",
        "dots_mathem_delivery", "order_change", "pending_cancellation"))


def require_write_capacity(snapshot):
    if len(dots.encoded(snapshot)) > MAX_BUNDLE - WRITE_HEADROOM:
        raise ValueError("too little private Library capacity to finish a Mathem shopping command")


def bind(home, value, build, stdin, stdout, *, upgrade=False, recover=False):
    required = {"library_file_id", "registration_file", "checkpoint_file"} if upgrade or recover else {"library_file_id"}
    dots.object_fields(value, {"library_file_id", "registration_file", "checkpoint_file", "target_registry"},
                       required)
    file_id = value["library_file_id"]
    if not isinstance(file_id, str) or not library.FILE_ID.fullmatch(file_id):
        raise ValueError("use the designated private Mathem Library file")
    path = home / POINTER
    prior = read_binding(path) if os.path.lexists(path) else None
    program = program_identity(build)
    if prior and (prior["file"] != file_id or not (upgrade or recover) and prior["program"] != program):
        raise ValueError("restore this household's original Mathem file and build")
    registration = value.get("registration_file")
    staged = home / STAGED_KEY
    if prior is None and registration is None and dots_mathem.has_retained_library_key(home):
        raise ValueError(dots_mathem.RESTORE_LIBRARY_REGISTRATION)
    if registration is not None:
        key = read_key(registration)
    elif prior:
        key = bound_key(home, prior)
    elif os.path.lexists(staged):
        key = read_key(staged)
    else:
        key = secrets.token_bytes(32)
    if prior and prior["key_sha256"] != library.digest(key):
        raise ValueError("use the private key for the original Mathem household")
    binding = {**(prior or {}), "file": file_id, "program": program, "key_sha256": library.digest(key)}
    register = Register(home, binding, key, stdin, stdout, upgrade=upgrade or recover)
    if "checkpoint_file" in value:
        verify_floor(_json(_read_file(Path(value["checkpoint_file"]), 4096)), register.current)
    root = home / "native-mathem"
    with ExitStack() as locks:
        if os.path.lexists(root):
            dots.existing_root(root)
            locks.enter_context(file_lock(root / "command.lock"))
        if register.version == 0:
            if registration is not None or "target_registry" in value or not root.is_dir():
                raise ValueError("enroll a freshly initialized Mathem home or reopen its original versioned file")
            config = dots_mathem.configuration(dots_mathem.read_record(root / "config.json"))
            if dots_mathem.read_record(home / "native-mathem-enrollment.json") != dots_session.target_owner(root, config):
                raise ValueError("Mathem enrollment does not match the designated account")
            registry = dots_session.native_ownership(locks, root, config, new=False)
            snap = capture(root, config)
            if snap["calls"] or guarded(snap["state"]):
                raise ValueError("enroll before any Mathem command, cart change or checkout")
            require_write_capacity(snap)
            register.journal = {"snapshot": snap, "pending": None}
        else:
            if not prior and registration is None:
                raise ValueError("reopen the original private Mathem registration")
            config = register.journal["snapshot"]["config"]
            if recover:
                from core import STATE_VERSION
                if (register.program.get("interface_version") != program["interface_version"]
                        or register.journal["snapshot"]["state"].get("version") != STATE_VERSION):
                    raise ValueError("use the original Mathem build to recover this incompatible state or interface")
                # Recovery updates this same authenticated envelope. Only an idle,
                # explicit upgrade may transfer the registration to a new build.
                binding["program"] = register.program
            elif register.program != program:
                from core import StateStore
                from recipes import RecipeStore

                state = register.journal["snapshot"]["state"]
                retired = register.journal.get("retired_programs", [])
                if program["source_commit"] in retired or program["interface_version"] < register.program["interface_version"]:
                    raise ValueError("cannot reopen a retired Mathem build or incompatible program interface")
                if register.journal["pending"] or dots_mathem.frame_live(state.get("dots_mathem_live_write")) or any(state.get(key) for key in (
                        "pending_checkout", "pending_cart_change", "dots_mathem_delivery",
                        "pending_cancellation", "order_change")):
                    raise ValueError("reconcile Mathem with library-recover or the original build "
                                     + register.program["source_commit"] + " before upgrade")
                with tempfile.TemporaryDirectory(dir=home) as staging:
                    stage = Path(staging)
                    restore(stage, register.journal)
                    current = dots_mathem.checked_state(stage, config)
                    StateStore(current, dots_mathem.settings_for(config))
                    RecipeStore(current / "recipes.sqlite3", config["household"]).search(limit=1)
                    register.journal["snapshot"] = capture(stage, config)
                    register.journal["retired_programs"] = [*retired, register.program["source_commit"]]
            if root.exists() and (not prior or dots_mathem.read_record(root / "config.json") != config):
                raise ValueError("restore into an unused Mathem home or the original bound installation")
            # The commerce state keeps its original fully bound configuration; only the
            # local registry path can differ on a replacement scratch computer.
            local = dict(config)
            if location := value.get("target_registry", binding.get("target_registry")):
                if prior and location != binding.get("target_registry", config.get("target_registry")):
                    raise ValueError("use the target registry already bound to this Mathem installation")
                local["target_registry"] = location
            dots_mathem.configuration(local)
            original_root = registry_owner(root, local, binding)
            active_tab = dots_mathem_rebind.tabs(config, register.journal["snapshot"]["state"])[-1]
            registry = dots_session.native_ownership(locks, original_root, local, new=True, active_tab=active_tab)
            binding["target_root"] = str(original_root)
            if "target_registry" in local:
                binding["target_registry"] = local["target_registry"]
        witness = marker(registry, config)
        if os.path.lexists(witness) and dots_mathem.read_record(witness) != claim(binding):
            raise ValueError("restore the original Mathem Library registration for this account")
        candidate = register.candidate() if not register.version or register.program != binding["program"] else None
        if not register.version:
            # A staged key alone has issued no permit. The durable pointer identifies
            # the exact file, build and key before the final retained-key name fences this home.
            if not os.path.lexists(key_path(home, binding)):
                publish_key(staged, key)
            write_json(path, binding)
        destination = retain_key(home, key)
        if not register.version and os.path.lexists(staged):
            staged.unlink()
            _sync_directory(home)
        dots_session.publish_native_record(witness, claim(binding))
        if candidate is not None:
            register.publish(candidate)
        else:
            register.remember()
    return {"ok": True, "status": "library_upgraded" if upgrade else "library_bound",
            "previous_program_commit": register.program["source_commit"], "program_commit": program["source_commit"],
            "library_checkpoint": register.current,
            "registration_file": str(destination), "registration_sha256": library.digest(key),
            "pending": register.journal["pending"], "dispatch": False}


def recovery_allowed(pending, request):
    operation = request.get("operation")
    action = request.get("action", {"cart": "get", "orders": "list", "delivery": "list"}.get(operation))
    if operation in ("health", "status") or (operation, action) in {("orders", "list"), ("orders", "get"),
            ("cart", "get"), ("delivery", "list"), ("delivery", "options")}:
        return "inspect"
    if pending.get("operation") == "mathem_cancel_submit":
        if (operation == "orders" and action == "cancel_reconcile" and pending.get("confirmation_id")
                and request.get("confirmation_id") == pending["confirmation_id"]
                and request.get("order_id", pending["order_id"]) == pending["order_id"]
                and request.get("response_view", "full") in ("full", "agent")
                and request.keys() <= {"operation", "action", "confirmation_id", "order_id", "response_view"}):
            return "reconcile"
        return None
    actions = {"manipulate_cart": {("cart", "reconcile_change"), ("cart", "accept_current"), ("cart", "reconcile")},
               "select_delivery_slot": {("delivery", "reconcile"), ("delivery", "accept_current")},
               "mathem_checkout_submit": {("checkout", "reconcile")}}
    return "reconcile" if (operation, action) in actions.get(pending.get("operation"), ()) else None


def claim(binding):
    return {"format": FORMAT, "file": binding["file"], "key_sha256": binding["key_sha256"]}


def checked_recovery(pending, state, request):
    mode = recovery_allowed(pending or {}, request)
    if mode == "inspect" or mode == "reconcile" and pending["operation"] == "mathem_cancel_submit":
        return mode
    op, action = request.get("operation"), request.get("action")
    if not pending or mode != "reconcile":
        raise ValueError("Library recovery permits inspection or reconciliation of the original write only")
    if op == "checkout":
        target = pending.get("confirmation_id") or (state.get("pending_checkout") or {}).get("confirmation_id")
        keys = {"operation", "action", "confirmation_id", "order_id"}
        matched = target and request.get("confirmation_id") == target
    elif op == "delivery":
        keys = {"operation", "action", "operation_id", "current_delivery_date", "current_digest"}
        matched = request.get("operation_id") == pending["request_id"]
    else:
        keys = {"operation", "action", "operation_id", "cart_digest", "response_view"}
        target = pending.get("cart_operation_id") or (state.get("pending_cart_change") or {}).get("operation_id")
        matched = target and request.get("operation_id") == target and action in {"reconcile_change", "accept_current"}
    if not matched or not request.keys() <= keys:
        raise ValueError("use the exact original Mathem confirmation or cart/delivery operation for recovery")
    return mode


def bank_handoff_recorded(snapshot, pending):
    """A persisted post-click receipt allows an early read of the same payment."""
    state = snapshot["state"]
    current = state.get("pending_checkout") or {}
    if (state.get("dots_mathem_live_write") or not current.get("authentication_context")
            or current.get("confirmation_id") != pending["confirmation_id"]):
        return False
    encoded = snapshot["calls"].get(pending["request_id"] + ".receipt.json")
    if encoded is None:
        return False
    receipt = _json(base64.b64decode(encoded, validate=True))
    result = receipt.get("result") or {}
    return (receipt.get("ok") is True and receipt.get("request_id") == pending["request_id"]
            and result.get("confirmation_id") == pending["confirmation_id"]
            and result.get("payment_followup_required") is True
            and result.get("authentication_status") in {"challenge", "awaiting_outcome"})


def cancellation_settled(pending, state):
    # An active order after a lost click is inconclusive. Only the original
    # cancellation's terminal record releases this register for another write.
    confirmation = pending["confirmation_id"]
    order = pending["order_id"]
    proof = (state.get("protected_results") or {}).get(confirmation) or {}
    result = proof.get("result") or {}
    return (not state.get("pending_cancellation") and not dots_mathem.frame_live(state.get("dots_mathem_live_write"))
            and proof.get("kind") == "cancellation" and proof.get("target_id") == order
            and result.get("confirmation_id") == confirmation and result.get("order_id") == order
            and result.get("retry_allowed") is False
            and (result.get("cancelled") is True or result.get("cancelled") is False
                 and result.get("status") in {"not_dispatched", "delivered"}))


def checkout_not_dispatched(pending, state):
    if not pending or pending["operation"] != "mathem_checkout_submit":
        return False
    confirmation = pending.get("confirmation_id")
    proof = (state.get("protected_results") or {}).get(confirmation, {})
    result = proof.get("result", {})
    return bool(confirmation and proof.get("kind") == "checkout" and result.get("confirmation_id") == confirmation
                and result.get("status") == "not_dispatched" and result.get("confirmed") is False
                and result.get("retry_allowed") is False)


def registry_owner(root, config, binding):
    # A fresh task can use the same existing machine under another install path.
    # Keep its original registry claims; their account, config, file and key must agree.
    registry = Path(config.get("target_registry", Path.home() / ".meal-concierge-dots-targets"))
    if os.path.lexists(registry):
        dots.existing_root(registry)
    witness = marker(registry, config)
    if not os.path.lexists(witness):
        return root
    if dots_mathem.read_record(witness) != claim(binding):
        raise ValueError("restore the Mathem file registered for this account")
    owner = dots_mathem.read_record(registry / (dots_mathem.cart_target(config) + ".json"))
    prior = Path(owner["root"])
    if not prior.is_absolute() or owner != dots_session.target_owner(prior, config):
        raise ValueError("the original Mathem target ownership changed")
    return prior


def run(home, action, value, build, reader, stdin, stdout, emit):
    home = dots.existing_root(home)
    with file_lock(home / ".mathem-library.lock"):
        if action in {"library-bind", "library-upgrade"}:
            return bind(home, value, build, stdin, stdout, upgrade=action == "library-upgrade")
        recovery = action == "library-recover"
        if recovery:
            registration = {k: v for k, v in value.items() if k not in {"request", "request_id"}}
            bind(home, registration, build, stdin, stdout, recover=True)
            value = {k: v for k, v in value.items() if k in {"request", "request_id"}}
        elif action not in {"library-call", "library-receipt"}:
            raise ValueError("unsupported Mathem Library action")
        pointer = home / POINTER
        if not os.path.lexists(pointer):
            registration = workspace_registration(home)
            raise ValueError(registration.get("next_action") or (
                "No local Mathem Library registration was found. Follow tools.native_mathem for this household. "
                "For first-time Library setup, use native-mathem library-bind after enrollment and before the "
                "first Mathem command. For an existing private Library file, reopen its original registration."))
        binding = read_binding(pointer)
        if not recovery and binding["program"] != program_identity(build):
            raise ValueError("use the original published Mathem build for this Library registration")
        retained = key_path(home, binding)
        if "checkpoint" not in binding and not os.path.lexists(retained):
            raise ValueError("finish native-mathem library-bind in this home with the original private Library file")
        register = Register(home, binding, read_key(retained), stdin, stdout)
        journal = register.journal
        if journal is None:
            raise ValueError("Mathem enrollment was not completed")
        with ExitStack() as locks:
            temp = locks.enter_context(tempfile.TemporaryDirectory(prefix=".mathem-library-command-", dir=home))
            root = Path(temp)
            config = restore(root, journal)
            if recovery:
                from recipes import RecipeStore
                bank = root / "state" / "recipes.sqlite3"
                with closing(sqlite3.connect(bank)) as conn:
                    before = RecipeStore._metadata(conn)
                    RecipeStore(bank, config["household"]).search(limit=1)
                    if not before or before != RecipeStore._metadata(conn):
                        raise ValueError("use the original Mathem build to recover this recipe bank schema")
            local = {**config, **({"target_registry": binding["target_registry"]} if "target_registry" in binding else {})}
            owner_root = Path(binding.get("target_root", home / "native-mathem"))
            registry = dots_session.native_ownership(locks, owner_root, local, new=False)
            if dots_mathem.read_record(marker(registry, config)) != claim(binding):
                raise ValueError("reopen the Mathem Library file registered for the original account")
            command = "receipt" if action == "library-receipt" else "call"
            pending = journal["pending"]
            original = value.get("request_id")
            if not isinstance(original, str) or not re.fullmatch(UUID, original):
                raise ValueError("use a canonical Mathem command UUID")
            duplicate = command == "receipt" or (root / "calls" / (original + ".json")).is_file()
            mode = checked_recovery(pending, journal["snapshot"]["state"], value.get("request", {})) if recovery and not duplicate else None
            if pending and not duplicate:
                request = value.get("request", {})
                mode = recovery_allowed(pending, request)
                exact_checkout_read = (
                    pending["operation"] == "mathem_checkout_submit" and pending.get("confirmation_id")
                    and request == {"operation": "checkout", "action": "reconcile",
                                    "confirmation_id": pending["confirmation_id"]}
                )
                early_read = mode == "reconcile" and wall_time() <= dots.timestamp(pending["expires_at"]).timestamp()
                if mode is None or (early_read and not (exact_checkout_read and bank_handoff_recorded(journal["snapshot"], pending))):
                    waiting = {"ok": False, "status": "original_write_pending", "pending": pending,
                               "library_checkpoint": register.current, "dispatch": False}
                    if exact_checkout_read:
                        waiting["next"] = (
                            "Keep the original tab open. After pending.expires_at, call checkout.reconcile with "
                            "a fresh command UUID and the same confirmation_id to verify the merchant receipt."
                        )
                    return waiting
            publication_failed = False
            issued = False
            expired_before_emit = False

            def before_frame(frame):
                nonlocal issued, publication_failed, expired_before_emit
                if frame["effect"] == "write":
                    if recovery or pending and mode is not None:
                        raise RetailPreDispatchError("Mathem reconciliation cannot issue another merchant write")
                    try:
                        snapshot = capture(root, config)
                        require_write_capacity(snapshot)
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        raise RetailPreDispatchError("Mathem could not save the original operation before dispatch") from exc
                    operation = frame.get("operation", frame.get("tool"))
                    state = snapshot["state"]
                    if operation == "manipulate_cart":
                        guarded_write = state.get("pending_cart_change")
                    elif operation == "select_delivery_slot":
                        guarded_write = (state.get("dots_mathem_delivery") or {}).get("operation_id") == original
                    elif operation == "mathem_cancel_submit":
                        cancellation = state.get("pending_cancellation") or {}
                        active = state.get("dots_mathem_live_write") or {}
                        request = value.get("request", {})
                        guarded_write = (
                            cancellation.get("status") == "clicking" and request.get("action") == "cancel_confirm"
                            and cancellation.get("confirmation_id") == request.get("confirmation_id")
                            and cancellation.get("order_id") == request.get("order_id") == frame["arguments"].get("order_id")
                            and active.get("operation") == operation and active.get("operation_id") == original
                            and active.get("call_id") == frame["call_id"]
                        )
                    elif operation == "mathem_checkout_submit":
                        guarded_write = (state.get("pending_checkout") or {}).get("status") == "clicking"
                    else:
                        guarded_write = False
                    if not guarded_write:
                        raise RetailPreDispatchError("Mathem write has no restorable original commerce operation")
                    journal["snapshot"] = snapshot
                    journal["pending"] = {"request_id": original, "call_id": frame["call_id"],
                                          "operation": operation,
                                          "expires_at": frame["expires_at"]}
                    if operation == "mathem_cancel_submit":
                        journal["pending"].update(order_id=cancellation["order_id"], confirmation_id=cancellation["confirmation_id"])
                    elif operation == "mathem_checkout_submit":
                        journal["pending"]["confirmation_id"] = state["pending_checkout"]["confirmation_id"]
                    elif operation == "manipulate_cart":
                        journal["pending"]["cart_operation_id"] = state["pending_cart_change"]["operation_id"]
                    try:
                        register.publish()
                    except Exception as exc:
                        publication_failed = True
                        raise RetailPreDispatchError("Mathem Library write permit was not confirmed") from exc
                    if wall_time() >= dots.timestamp(frame["expires_at"]).timestamp():
                        expired_before_emit = True
                        raise RetailPreDispatchError("Mathem Library publication expired before merchant dispatch")
                    issued = True
                emit(frame)

            result = dots_mathem.command_body(root, config, command, value, reader, before_frame,
                                              registry, dots_session.target_owner(owner_root, local), from_library=True)
            if publication_failed:
                raise ValueError("Mathem checkpoint was not confirmed; reopen the original private file")
            if not duplicate:
                journal["snapshot"] = capture(root, config)
                state = journal["snapshot"]["state"]
                finished = not any(state.get(k) for k in ("pending_cart_change",
                                                          "pending_checkout", "dots_mathem_delivery")) and not dots_mathem.frame_live(
                                                              state.get("dots_mathem_live_write"))
                # managed_product_apply_fence prevents checkout until a fresh product
                # plan succeeds; it is separate from the original exact cart write.
                if (journal["pending"] or {}).get("operation") == "mathem_cancel_submit":
                    if cancellation_settled(journal["pending"], state):
                        journal["pending"] = None
                elif finished and (expired_before_emit or checkout_not_dispatched(journal["pending"], state)
                                 or (issued or mode == "reconcile") and result.get("ok")):
                    journal["pending"] = None
                register.publish()
            return {**result, "library_checkpoint": register.current, "library_pending": journal["pending"]}


def execute(home, action, build):
    with dots_session.input_mode():
        reader = dots_session.Input(maximum=dots_mathem.MAX_LINE)
        value = reader.line(time.monotonic() + 60)
        result = run(home, action, value, build, reader, sys.stdin.buffer, sys.stdout, dots_session.emit)
    return result, 0 if result["ok"] else 1

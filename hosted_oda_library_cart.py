"""Use the ordinary Oda shopping protocol with one private versioned Library file."""

import base64
from datetime import timedelta
import hmac
import json
import os
import secrets
import stat
import tempfile
import uuid

import hosted_oda
import hosted_oda_cart as cart
import hosted_oda_library as library
import hosted_oda_menu
from dots_onboarding import ODA_LIBRARY_WITHOUT_MENU
from hosted_oda_checkout import verified_provider_result
from install import write_json
from on_demand import _json, _read_file, _sync_directory


FORMAT = "meal-concierge-oda-shopping-v2"
SEED = "Meal Concierge private Oda shopping register v2"
# Keep space for a maximum-size active operation, including its final receipt.
MAX_ARCHIVE_BYTES = 2 * cart.JOURNAL_LIMIT
MAX_WIRE_BYTES = 5 * cart.JOURNAL_LIMIT


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def checkpoint(binding):
    return {"library_file_id": binding["file"], "version": binding["version"], "sha256": binding["digest"]}


def read_for_binding(state, file_id, stdin, stdout, checkpoint_file):
    known = None
    if checkpoint_file is not None:
        known = _json(_read_file(checkpoint_file, 4096))
        if (not isinstance(known, dict) or set(known) != {"library_file_id", "version", "sha256"}
                or known["library_file_id"] != file_id or type(known["version"]) is not int or known["version"] < 1
                or not isinstance(known["sha256"], str) or not library.HEX.fullmatch(known["sha256"])):
            raise ValueError("use the previously confirmed checkpoint of this private Oda shopping file")
    version, data = library.read_current(state, file_id, stdin, stdout, limit=MAX_WIRE_BYTES)
    if known is not None and (version < known["version"]
                              or version == known["version"] and library.digest(data) != known["sha256"]):
        raise ValueError("the private Oda shopping file differs from its last confirmed checkpoint")
    return version, data, known


def header(binding, version):
    return {"format": FORMAT, "file": binding["file"], "version": version, "connection": binding["connection"],
            "program": binding["program"], "registration_sha256": library.digest(bytes.fromhex(binding["registration"]))}


def encrypt(binding, version, journal):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    metadata = header(binding, version)
    nonce = secrets.token_bytes(12)
    cipher = AESGCM(bytes.fromhex(binding["registration"]))
    sealed = cipher.encrypt(nonce, encoded(journal), encoded(metadata))
    return encoded({**metadata, "nonce": nonce.hex(), "sealed": base64.b64encode(sealed).decode("ascii")})


def decrypt(binding, version, data):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if (version <= 0 or version < binding["version"] or
            (version == binding["version"] and binding.get("digest") != library.digest(data))):
        raise ValueError("the original Oda shopping registration is missing or rolled back")
    envelope = _json(data)
    metadata = header(binding, version)
    if (not isinstance(envelope, dict) or envelope.keys() != metadata.keys() | {"nonce", "sealed"}
            or any(envelope[k] != v for k, v in metadata.items())):
        raise ValueError("use the original Oda shopping file, private registration, connection and published build")
    try:
        nonce = bytes.fromhex(envelope["nonce"])
        if len(nonce) != 12:
            raise ValueError
        ciphertext = base64.b64decode(envelope["sealed"], validate=True)
        plaintext = AESGCM(bytes.fromhex(binding["registration"])).decrypt(nonce, ciphertext, encoded(metadata))
    except (ValueError, TypeError, InvalidTag):
        raise ValueError("the private Oda shopping registration failed authentication") from None
    journal = _json(plaintext)
    required = {"ledger", "history", "retired", "account", "planning_source"}
    if not isinstance(journal, dict) or not required <= journal.keys() <= required | {
            "one_product_transfer", "order_reports", "planning_checkpoint", "planning_checkpoint_stale",
            "planning_receipts", "planning_context", "planning_reviews", "previous_programs"}:
        raise ValueError("the original Oda shopping checkpoint format changed")
    if type(journal["retired"]) is not bool or (binding.get("retired") and not journal["retired"]):
        raise ValueError("the original retired Oda shopping file changed")
    return journal


def remember(state, binding, journal, version, data):
    binding.update(version=version, digest=library.digest(data), retired=journal["retired"],
                   planning_source_bound=journal["planning_source"] is not None)
    write_json(state / cart.LIBRARY_BINDING, binding)


def publish(state, binding, journal, version, stdin, stdout):
    proposal = encrypt(binding, version + 1, journal)
    library.replace_current(state, binding["file"], version, proposal, stdin, stdout, limit=MAX_WIRE_BYTES)
    remember(state, binding, journal, version + 1, proposal)


def program_identity(build):
    verified = library.build_identity(build)
    return {key: verified[key] for key in library.PORTABLE_BUILD}


def ownership_marker(binding):
    return {"library_shopping_file": binding["file"],
            "private_registration_sha256": library.digest(bytes.fromhex(binding["registration"]))}


def recovery_file(state, binding):
    fingerprint = ownership_marker(binding)["private_registration_sha256"]
    destination = state / f"oda-shopping-{fingerprint}.key"
    content = (binding["registration"] + "\n").encode("ascii")
    if not os.path.lexists(destination):
        with tempfile.NamedTemporaryFile(dir=state) as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, destination)
            except FileExistsError:
                pass
        _sync_directory(state)
    cart.private_path(destination, stat.S_ISREG)
    if not hmac.compare_digest(_read_file(destination, len(content)), content):
        raise ValueError("the original private Oda recovery key file changed")
    return destination, fingerprint


def new_binding(file_id, secret, connection, program):
    return {"format": FORMAT, "file": file_id, "registration": secret, "connection": connection,
            "program": program, "version": 0, "retired": False, "planning_source_bound": False}


def empty_journal(planning_home):
    source = hosted_oda_menu.bind_registered_source(planning_home) if planning_home is not None else None
    return {"ledger": {"key": secrets.token_hex(16), "write_generation": 0, "current": None},
            "history": {}, "retired": False, "account": None, "planning_source": source}


def enrollment_receipt(binding, key_file, fingerprint, journal):
    result = {"ok": True, "status": "library_retired" if binding["retired"] else "library_shopping_bound",
              "library_file_id": binding["file"], "registration_file": str(key_file), "registration_sha256": fingerprint,
              "library_version": binding["version"], "library_checkpoint": checkpoint(binding),
              "planning_source_bound": binding["planning_source_bound"], "dispatch": False}
    if not binding["planning_source_bound"] and not binding["retired"]:
        result["next"] = ODA_LIBRARY_WITHOUT_MENU
    if journal.get("planning_checkpoint") and not journal.get("planning_checkpoint_stale"):
        result["planning_checkpoint_sha256"] = library.digest(encoded(journal["planning_checkpoint"]))
    return result


def bind(state, file_id, registration, plugin, build, stdin, stdout, *, planning_home=None, transfer_one_product=False,
         checkpoint_file=None):
    """First use consumes an unused v2 seed. Reopening authenticates the same live file."""
    if (not library.FILE_ID.fullmatch(file_id) or cart.in_dot_workspace(state)
            or os.path.lexists(state / cart.BINDING_NAME)
            or (registration is not None and not library.HEX.fullmatch(registration))):
        raise ValueError("use the original scratch installation, private shopping file and registration")
    program = program_identity(build)
    connection = library.digest(plugin.encode())
    path, marker = state / cart.LIBRARY_BINDING, state / cart.GENERATION_NAME
    existing = cart.read_private(path) if os.path.lexists(path) else None
    if transfer_one_product:
        if registration is None or not existing:
            raise ValueError("transfer the original one-product household with a separately preserved private key file")
        binding = new_binding(file_id, registration, connection, program)
        return transfer(state, existing, binding, planning_home, stdin, stdout, checkpoint_file)
    if existing is not None:
        if (existing.get("format") != FORMAT or existing["file"] != file_id
                or existing["program"] != program or existing["connection"] != connection):
            raise ValueError("this household already belongs to its original Oda registry, connection and build")
        if existing["version"] and registration is not None and not hmac.compare_digest(registration, existing["registration"]):
            raise ValueError("use the original private Oda shopping registration")
    secret = registration or (existing["registration"] if existing else secrets.token_hex(32))
    binding = new_binding(file_id, secret, connection, program)
    if existing and secret == existing["registration"]:
        binding = existing.copy()
    witness = cart.read_private(marker) if os.path.lexists(marker) else None
    if witness is not None and witness != ownership_marker(existing or binding):
        raise ValueError("recover the original household's Oda registration")
    version, data, _ = read_for_binding(state, file_id, stdin, stdout, checkpoint_file)
    if version == 0:
        if registration is not None or binding["version"] or data != SEED.encode() or (witness and not existing):
            raise ValueError("first use requires an unused dedicated Oda shopping seed and exclusive ordinary cart")
        journal = empty_journal(planning_home)
    else:
        if registration is None and not existing:
            raise ValueError("the existing Oda shopping file requires its original private registration")
        journal = decrypt(binding, version, data)
        if planning_home is not None and hosted_oda_menu.bind_registered_source(planning_home) != journal["planning_source"]:
            raise ValueError("use the planning installation originally registered for Oda shopping")
    # Save the private recovery key before attempting enrollment, including if
    # the provider commits the new version but the host loses its continuation.
    key_file, fingerprint = recovery_file(state, binding)
    write_json(path, binding)
    write_json(marker, ownership_marker(binding))
    if version:
        remember(state, binding, journal, version, data)
    else:
        publish(state, binding, journal, version, stdin, stdout)
    return enrollment_receipt(binding, key_file, fingerprint, journal)


def verify_upgrade_receipts(journal, file_id, plugin):
    """Exercise the target's ordinary historical reader before fencing the issuing build."""
    def verify(operation, record):
        cart.verify_record(record)
        if (record["operation_id"] != operation or record["owner"] != file_id or record["plugin_id"] != plugin
                or record["status"] not in cart.FINISHED):
            raise ValueError("a shopping receipt does not belong to this settled register")
        cart.status_view(record)

    try:
        if transferred := journal.get("one_product_transfer"):
            # The v2 envelope authenticates the retained v1 journal; its records
            # use the original registration and the hashed plugin identifier.
            previous = transferred["journal"]
            original = {"file": file_id, "registration": journal["ledger"]["key"], "connection": library.digest(plugin.encode()),
                        "version": 0, "retired": False}
            source = library.open_checkpoint(original, previous["version"], encoded(previous))
            if not source["current"] or not library.HEX.fullmatch(transferred["sha256"]):
                raise ValueError("the transferred registration has no original one-product receipt")
            for record in (source["current"], *source["history"].values()):
                cart.status_view(record)
        for operation, record in journal["history"].items():
            verify(operation, record)
        if current := journal["ledger"]["current"]:
            verify(current["operation_id"], current)
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError("the target build cannot reopen an original Oda shopping receipt; keep the issuing build") from exc


def upgrade(state, file_id, registration, plugin, build, stdin, stdout, *, checkpoint_file=None):
    """Move the same authenticated, settled shopping file to the selected published program."""
    if cart.in_dot_workspace(state) or os.path.lexists(state / cart.BINDING_NAME):
        raise ValueError("upgrade the original ordinary Oda Library shopping register")
    path, marker = state / cart.LIBRARY_BINDING, state / cart.GENERATION_NAME
    existing = cart.read_private(path) if os.path.lexists(path) else None
    target = program_identity(build)
    connection = library.digest(plugin.encode())
    if existing is not None:
        if (existing.get("format") != FORMAT or existing.get("retired") is not False
                or existing.get("connection") != connection or not library.valid_program(existing.get("program"))
                or type(existing.get("version")) is not int or existing["version"] < 1):
            raise ValueError("use the original published active ordinary Oda registration and connection")
        if file_id is None:
            file_id = existing["file"]
        if registration is None:
            registration = existing["registration"]
    elif checkpoint_file is None:
        raise ValueError("recover the original Library file, private registration and last confirmed checkpoint")
    if (not isinstance(file_id, str) or not library.FILE_ID.fullmatch(file_id)
            or not isinstance(registration, str) or not library.HEX.fullmatch(registration)):
        raise ValueError("use the original private Oda shopping file and registration")
    binding = new_binding(file_id, registration, connection, target)
    if existing is not None:
        if file_id != existing["file"] or not hmac.compare_digest(registration, existing["registration"]):
            raise ValueError("the original Library file and private registration must match")
        binding.update(version=existing["version"], digest=existing["digest"])
    witness = cart.read_private(marker) if os.path.lexists(marker) else None
    if (existing is not None or witness is not None) and witness != ownership_marker(binding):
        raise ValueError("recover the original private Oda shopping ownership marker")

    version, data, known = read_for_binding(state, file_id, stdin, stdout, checkpoint_file)
    if not version:
        raise ValueError("upgrade requires the original published shopping register")
    envelope = _json(data)
    source = envelope.get("program") if isinstance(envelope, dict) else None
    if not library.valid_program(source) or source["interface_version"] != target["interface_version"]:
        raise ValueError("the Oda shopping program interface is incompatible with this upgrade")
    # The source identity in the envelope is untrusted until decrypt authenticates
    # it together with the file, revision, connection and original key.
    journal = decrypt({**binding, "program": source}, version, data)
    prior = journal.get("previous_programs", [])
    if (journal["retired"] or not isinstance(prior, list)
            or any(not isinstance(item, str) or not library.HEX.fullmatch(item) for item in prior)
            or library.digest(encoded(target)) in prior):
        raise ValueError("a retired Oda shopping register or superseded program cannot be reactivated")
    if existing is not None and existing["program"] != source:
        if source != target or library.digest(encoded(existing["program"])) not in prior:
            raise ValueError("another build already upgraded this register; reopen its winning registration")
    if existing is None and source != target and version != known["version"]:
        raise ValueError("use the latest confirmed checkpoint to upgrade from a recovered shopping home")

    with hosted_oda_menu.upgraded_planning_source(journal) as (planning_source, refreshed):
        proof = journal.get("planning_checkpoint")
        stale = proof is not None and refreshed is None
        if (source != target or planning_source != journal["planning_source"]
                or refreshed is not None and refreshed != proof or stale != bool(journal.get("planning_checkpoint_stale"))):
            require_settled(journal)
            journal["planning_source"] = planning_source
            if refreshed is not None:
                journal["planning_checkpoint"] = refreshed
            if stale:
                journal["planning_checkpoint_stale"] = True
            else:
                journal.pop("planning_checkpoint_stale", None)
            if source != target:
                verify_upgrade_receipts(journal, file_id, plugin)
                journal.setdefault("previous_programs", []).append(library.digest(encoded(source)))
            key_file, fingerprint = recovery_file(state, binding)
            # CAS also fences older clients racing a new purchase. Preserve the
            # old local binding until the replacement is independently read back.
            data = encrypt(binding, version + 1, journal)
            library.replace_current(state, file_id, version, data, stdin, stdout, limit=MAX_WIRE_BYTES)
            version += 1
        else:
            key_file, fingerprint = recovery_file(state, binding)
        if witness is None:
            write_json(marker, ownership_marker(binding))
        remember(state, binding, journal, version, data)
    result = {**enrollment_receipt(binding, key_file, fingerprint, journal), "status": "library_shopping_upgraded"}
    if refreshed is None and planning_source is not None:
        result["planning_checkpoint_next"] = {
            "action": "checkpoint_planning", "planning_home": planning_source["home"],
            "required_receipts": ["menu_save_request_id", "menu_read_request_id"],
            "next": "Use the completed save and read receipts for the intended current menu to checkpoint it for recovery."}
    return result


def transfer(state, existing, binding, planning_home, stdin, stdout, checkpoint_file):
    """Replace one proven restored v1 register exactly once, then fix the local pins."""
    if (existing.get("file") != binding["file"] or existing.get("connection") != binding["connection"]
            or existing.get("retired") is not False):
        raise ValueError("use the original active one-product registration and attached Oda connection")
    is_v2 = existing.get("format") == FORMAT
    if is_v2:
        if existing["program"] != binding["program"] or existing["registration"] != binding["registration"]:
            raise ValueError("use the same original shopping transfer key and installed program")
        binding = existing.copy()
    version, data, _ = read_for_binding(state, binding["file"], stdin, stdout, checkpoint_file)
    if version == 0:
        raise ValueError("transfer requires the witnessed terminal one-product file")
    witness = cart.read_private(state / cart.GENERATION_NAME)
    wire = _json(data)
    if not isinstance(wire, dict):
        raise ValueError("the original one-product shopping file is invalid")
    published = wire.get("format") == FORMAT
    if published:
        journal = decrypt(binding, version, data)
        provenance = journal.get("one_product_transfer")
        if not provenance:
            raise ValueError("this Oda shopping file has no witnessed one-product transfer")
        if planning_home is not None and hosted_oda_menu.bind_registered_source(planning_home) != journal["planning_source"]:
            raise ValueError("the original transferred planning source changed")
        previous = provenance["journal"]
        if (not is_v2 and (existing["version"] != previous["version"] or existing["digest"] != provenance["sha256"]
                            or existing["registration"] != previous["registration"])):
            raise ValueError("the published transfer does not witness this original one-product binding")
    else:
        if (is_v2 or existing.get("version") != version or existing.get("digest") != library.digest(data)
                or binding["registration"].encode() in data):
            raise ValueError("verify the latest original one-product ending and use a separate new private recovery key")
        previous = library.open_checkpoint(existing, version, data)
        original = previous["current"]
        # In v1 a restored ending requires both successful original responses
        # and a subsequent matched observation of an unreserved empty cart.
        if (previous["retired"] or not original or original["status"] != "restored"
                or not all(settled_one_product(row) for row in (original, *previous["history"].values()))
                or witness != {"library_registration": previous["registration"]}):
            raise ValueError("only an active one-product register with a verified restored cart and settled history can transfer")
        journal = empty_journal(planning_home)
        # Preserve the address HMAC namespace and exact source receipts. The
        # original v1 registration is a public identifier, never the AES key.
        journal["ledger"]["key"] = previous["registration"]
        journal["account"] = previous["account"]
        journal["one_product_transfer"] = {"sha256": library.digest(data), "journal": previous}
    if witness not in ({"library_registration": previous["registration"]}, ownership_marker(binding)):
        raise ValueError("restore the original local one-product or shopping ownership marker")
    key_file, fingerprint = recovery_file(state, binding)
    if not published:
        data = encrypt(binding, version + 1, journal)
        library.replace_current(state, binding["file"], version, data, stdin, stdout, limit=MAX_WIRE_BYTES)
        version += 1
    # Any old reader now encounters the incompatible v2 envelope, even if
    # this process stops between either of the two local atomic replacements.
    write_json(state / cart.GENERATION_NAME, ownership_marker(binding))
    remember(state, binding, journal, version, data)
    return {**enrollment_receipt(binding, key_file, fingerprint, journal), "one_product_source_version": previous["version"]}


def settled_one_product(record):
    if "frame" in record or "recovery_read" in record:
        return False
    if record["status"] == "aborted":
        return "add_response" not in record and "remove_response" not in record
    if record["status"] != "restored":
        return False
    added, removed = record["add_response"], record["remove_response"]
    return (added["frame_id"] != removed["frame_id"]
            and hosted_oda.response_time(added["observed_at"]) <= hosted_oda.response_time(removed["dispatched_at"])
            and record.get("recovery_observation", {}).get("cart", "empty_unreserved") == "empty_unreserved")


class ShoppingTransaction:
    """The same ledger and immutable receipts as the workspace, held in memory until CAS."""

    def __init__(self, journal, file_id):
        self.journal = journal
        self.owner = file_id
        self.saved = journal["ledger"]

    def receipt(self, operation):
        return self.journal["history"].get(operation)

    def archive(self, record):
        prior = self.journal["history"].setdefault(record["operation_id"], record)
        if prior != record:
            raise ValueError("the original Oda shopping history changed")

    def save(self, authority, record, grants_action):
        ledger = cart.ledger_value(authority, record)
        if not grants_action and ("menu" in record or "delivery" in record or cart.order_change(record)) and record["status"] in cart.FINISHED:
            self.archive(record)
            ledger = {**authority, "current": None}
        self.journal["ledger"] = ledger


def require_settled(journal):
    if (current := journal["ledger"]["current"]) and current["status"] not in cart.FINISHED:
        raise ValueError("settle the original cart, delivery, checkout or order action before this read or planning change")


def administrative_result(binding, operation, status, **fields):
    return {"ok": True, "status": status, "operation_id": operation, "dispatch": False,
            "library_version": binding["version"], "library_checkpoint": checkpoint(binding), **fields}


def witness_planning_context(journal, source, *, reviewed=False):
    digest = hosted_oda_menu.planning_context_digest(source)
    history = journal.setdefault("planning_context", {"current": None, "superseded": []})
    current = history["current"]
    if current == digest:
        return
    if digest in history["superseded"] and not reviewed:
        raise ValueError("this exact menu, list, stock and profile were superseded; review the intended current plan")
    if current is not None and current not in history["superseded"]:
        history["superseded"].append(current)
    history["current"] = digest
    history["menu_ref"] = source["menu_ref"]


def planning_review(state, binding, version, data, journal, operation, request, stdin, stdout):
    """Require new ordinary planning reads before reselecting a superseded context of the same menu."""
    action = request["action"]
    reviews = journal.setdefault("planning_reviews", {})
    prior = reviews.get(operation)
    if prior and (action == "status" or prior["status"] == "planning_context_reviewed"):
        if action == "status":
            cart.require_fields(request, ("action",))
        elif library.digest(encoded(request)) != prior["confirm_sha256"]:
            raise ValueError("this original planning review already ended")
        remember(state, binding, journal, version, data)
        return administrative_result(binding, operation, "historical_" + prior["status"])
    require_settled(journal)
    proof = journal.get("planning_checkpoint")
    history = journal.get("planning_context") or {}
    if journal["retired"] or not proof or not history.get("superseded"):
        raise ValueError("use the original witnessed planning checkpoint and shopping registration")
    source = journal["planning_source"]
    if action == "begin_planning_review":
        cart.require_fields(request, ("action", "planning_home", "current_library_version"))
        if (prior or request["planning_home"] != source["home"] or type(request["current_library_version"]) is not int
                or request["current_library_version"] != version or len(encoded(journal)) > MAX_ARCHIVE_BYTES
                or operation in journal["history"] or (journal["ledger"]["current"] or {}).get("operation_id") == operation):
            raise ValueError("open a fresh review of the original planning home at its latest confirmed Library version")
        with hosted_oda_menu.planning_checkpoint(source, source["home"], proof["save"]["request_id"],
                                                proof["read"]["request_id"], previous=proof) as candidate:
            context = hosted_oda_menu.planning_context_digest(candidate)
            if (context == history["current"] or context not in history["superseded"]
                    or candidate["menu_ref"] != history.get("menu_ref") or candidate["menu_ref"] != proof["menu_ref"]):
                raise ValueError("only superseded shopping inputs of the same current saved menu can be explicitly reviewed")
            reads = {name: str(uuid.uuid4()) for name in hosted_oda_menu.REVIEW_ACTIONS}
            review = {"version": version + 1, "operation_id": operation, "context_sha256": context,
                      "menu_ref": candidate["menu_ref"], "list_ref": candidate["list_ref"], "stock_ref": candidate["stock_ref"],
                      "expires_at": (cart.now() + timedelta(minutes=15)).isoformat(), "reads": reads}
            digest = library.digest(encoded(review))
            reviews[operation] = {"status": "awaiting_planning_review", "review": review, "review_digest": digest}
            publish(state, binding, journal, version, stdin, stdout)
            return administrative_result(binding, operation, "awaiting_planning_review", review_digest=digest,
                                         expires_at=review["expires_at"], menu_ref=review["menu_ref"],
                                         list_ref=review["list_ref"], stock_ref=review["stock_ref"],
                                         planning_reads=[{"request_id": identifier, "request": hosted_oda_menu.planning_review_request(name)}
                                                         for name, identifier in reads.items()])
    cart.require_fields(request, ("action", "review_digest", "accept_current_planning"))
    if (action != "confirm_planning_review" or not prior or prior["review_digest"] != request["review_digest"]
            or request["accept_current_planning"] is not True):
        raise ValueError("confirm the exact fresh planning review after reading the intended menu, shopping list and profile")
    review = prior["review"]
    if review["version"] != version or cart.now() >= hosted_oda.response_time(review["expires_at"]):
        raise ValueError("the planning review expired or the shopping register changed; start a fresh review")
    reads = review["reads"]
    with hosted_oda_menu.planning_checkpoint(source, source["home"], proof["save"]["request_id"], reads["menu"],
                                             previous=proof, review_reads=reads) as candidate:
        if (review["context_sha256"] != hosted_oda_menu.planning_context_digest(candidate)
                or candidate["menu_ref"] != history.get("menu_ref") or cart.now() >= hosted_oda.response_time(review["expires_at"])):
            raise ValueError("the original, current planning review changed")
        witness_planning_context(journal, candidate, reviewed=True)
        journal["planning_checkpoint"] = candidate
        journal.pop("planning_checkpoint_stale", None)
        reviews[operation] = {"status": "planning_context_reviewed", "confirm_sha256": library.digest(encoded(request))}
        publish(state, binding, journal, version, stdin, stdout)
        return administrative_result(binding, operation, "planning_context_reviewed", checkpoint_sha256=library.digest(encoded(candidate)))


def order_eligibility(state, binding, version, data, journal, operation, request, plugin, stdin, stdout):
    action = request["action"]
    reports = journal.setdefault("order_reports", {})
    existing = reports.get(operation)
    if action == "status" or action == "begin_order_eligibility" and existing:
        if action == "status":
            cart.require_fields(request, ("action",))
        else:
            cart.require_fields(request, ("action", "order_id", "authorized_addresses"))
            if request["order_id"] != existing["order_id"]:
                raise ValueError("this eligibility request belongs to a different order")
        remember(state, binding, journal, version, data)
        status = "historical_order_eligibility" if "result" in existing else "awaiting_order_eligibility"
        report = existing.get("result")
        if (action == "status" and isinstance(report, dict) and report.get("order_id")
                and report["order_id"] == existing.get("order_id")
                and report.get("tracking") in ("cancelled", "delivered", "failed")):
            historical = {key: report[key] for key in ("order_id", "tracking", "observed_at") if key in report}
            return administrative_result(binding, operation, status, **historical)
        return administrative_result(binding, operation, status)
    if journal["retired"]:
        raise ValueError("the original Oda shopping register was permanently retired")
    require_settled(journal)
    if action == "begin_order_eligibility":
        cart.require_fields(request, ("action", "order_id", "authorized_addresses"))
        if operation in journal["history"] or (journal["ledger"]["current"] or {}).get("operation_id") == operation:
            raise ValueError("this UUID belongs to an existing shopping operation")
        if len(encoded(journal)) > MAX_ARCHIVE_BYTES:
            raise ValueError("the shopping register is full")
        tool, arguments = hosted_oda.tool_request({"operation": "orders", "action": "change_handoff",
                                                  "response_view": "agent", "order_id": request["order_id"]})
        stamp = cart.now()
        frame = {"frame_id": uuid.uuid4().hex, "plugin_id": plugin, "issued_at": stamp.isoformat(),
                 "expires_at": (stamp + timedelta(minutes=5)).isoformat(), "tools": [
                     {"tool": "get_delivery_addresses", "arguments": {}}, {"tool": tool, "arguments": arguments},
                     {"tool": "get_order", "arguments": arguments}],
                 "native_browser": {"action": "read_order_eligibility", "order_id": request["order_id"]}}
        reports[operation] = {"order_id": request["order_id"], "frame": frame, "revision": version + 1}
        journal["account"] = cart.account_fingerprint(request["authorized_addresses"], journal["ledger"]["key"])
        publish(state, binding, journal, version, stdin, stdout)
        return administrative_result(binding, operation, "awaiting_order_eligibility", hosted_request=frame)
    if action != "observe_order_eligibility" or not existing or existing.get("revision") != version or "frame" not in existing:
        raise ValueError("use a fresh order eligibility read from the original, undisturbed shopping register")
    cart.require_fields(request, ("action", "frame_id", "plugin_id", "addresses", "address_observed_at",
                                  "tracking", "order", "browser", "order_observed_at"))
    frame = existing["frame"]
    _, observed = cart.bound_times({"account": journal["account"]}, frame, request, journal["ledger"]["key"], "order_observed_at")
    tracking = hosted_oda.orders_view("order_tracking", verified_provider_result(hosted_oda.provider_fields(request["tracking"])),
                                     {"order_number": existing["order_id"]})
    if tracking["status"] != "paid_and_modifiable" and (request["order"] is not None or request["browser"] is not None):
        raise ValueError("an ineligible order requires only its exact tracking and selected account observation")
    checked = hosted_oda.order_change_handoff(tracking, request["order"], request["browser"], request["addresses"])
    report = {"order_id": existing["order_id"], "tracking": checked["status"], "eligible_changes": checked.get("available_changes", []),
              "observed_at": observed.isoformat()}
    reports[operation] = {"order_id": existing["order_id"], "result": report}
    publish(state, binding, journal, version, stdin, stdout)
    if cart.now() >= hosted_oda.response_time(frame["expires_at"]):
        return administrative_result(binding, operation, "historical_order_eligibility", notice="read_expired_before_release")
    return administrative_result(binding, operation, "order_eligibility_observed", **report)


def planning_command(state, binding, version, data, journal, operation, request, stdin, stdout):
    action = request["action"]
    receipts = journal.setdefault("planning_receipts", {})
    prior = receipts.get(operation)
    request_digest = library.digest(encoded(request))
    if prior:
        if action == "status":
            cart.require_fields(request, ("action",))
        elif prior["request_sha256"] != request_digest:
            raise ValueError("the original planning command UUID belongs to a different request")
        remember(state, binding, journal, version, data)
        return administrative_result(binding, operation, "historical_" + prior["status"], checkpoint_sha256=prior["checkpoint_sha256"])
    if journal["retired"] or not journal["planning_source"]:
        raise ValueError("use the original active shopping registration with an enrolled planning source")
    require_settled(journal)
    if (operation in journal["history"] or (journal["ledger"]["current"] or {}).get("operation_id") == operation
            or len(encoded(journal)) > MAX_ARCHIVE_BYTES):
        raise ValueError("start a new planning command in an available original shopping file")
    fields = ("action", "planning_home", "menu_save_request_id", "menu_read_request_id")
    restoring = action == "restore_planning"
    if restoring:
        fields += ("checkpoint_sha256", "original_planning_home", "original_planning_retired")
    cart.require_fields(request, fields)
    source = journal["planning_source"]
    arguments = (request["planning_home"], request["menu_save_request_id"], request["menu_read_request_id"])
    if restoring:
        proof = journal.get("planning_checkpoint")
        if (not proof or journal.get("planning_checkpoint_stale") or request["checkpoint_sha256"] != library.digest(encoded(proof))
                or request["original_planning_retired"] is not True or request["original_planning_home"] != source["home"]):
            raise ValueError("confirm the exact original retired planning home and last registered checkpoint")
        verification = hosted_oda_menu.restored_planning_source(source, proof, *arguments)
    else:
        verification = hosted_oda_menu.planning_checkpoint(source, *arguments, previous=journal.get("planning_checkpoint"))
    with verification as verified:
        if restoring:
            journal["planning_source"] = verified
            status = "planning_source_restored"
        else:
            witness_planning_context(journal, verified)
            journal["planning_checkpoint"] = verified
            journal.pop("planning_checkpoint_stale", None)
            status = "planning_checkpoint_saved"
        digest = library.digest(encoded(journal["planning_checkpoint"]))
        receipts[operation] = {"status": status, "request_sha256": request_digest, "checkpoint_sha256": digest}
        publish(state, binding, journal, version, stdin, stdout)
        return administrative_result(binding, operation, status, checkpoint_sha256=digest)


def run(state, operation, request, plugin, build, stdin, stdout):
    if not isinstance(request, dict) or not isinstance(request.get("action"), str):
        raise ValueError("provide the original Oda shopping action")
    binding = cart.read_private(state / cart.LIBRARY_BINDING)
    if (binding.get("format") != FORMAT or binding["connection"] != library.digest(plugin.encode())
            or binding["program"] != program_identity(build)
            or cart.read_private(state / cart.GENERATION_NAME) != ownership_marker(binding)):
        raise ValueError("use the original Oda shopping registration, attached connection and installed build")
    version, data = library.read_current(state, binding["file"], stdin, stdout, limit=MAX_WIRE_BYTES)
    journal = decrypt(binding, version, data)
    action = request["action"]
    current = journal["ledger"]["current"]
    if previous := journal.get("one_product_transfer"):
        source = previous["journal"]
        original = source["current"] if source["current"]["operation_id"] == operation else source["history"].get(operation)
        if original is not None:
            if action != "status":
                raise ValueError("this UUID belongs to a historical one-product operation")
            cart.require_fields(request, ("action",))
            remember(state, binding, journal, version, data)
            return {**cart.status_view(original), "receipt_scope": "historical_one_product",
                    "one_product_source_version": source["version"], "one_product_source_sha256": previous["sha256"],
                    "library_version": version, "library_checkpoint": checkpoint(binding), "library_retired": journal["retired"]}
    if action == "retire":
        cart.require_fields(request, ("action",))
        if current and (current["operation_id"] != operation or current["status"] not in cart.FINISHED):
            raise ValueError("settle the original Oda shopping operation before retiring this file")
        if not journal["retired"]:
            journal["retired"] = True
            publish(state, binding, journal, version, stdin, stdout)
        else:
            remember(state, binding, journal, version, data)
        return {"ok": True, "status": "library_retired", "library_version": binding["version"],
                "library_checkpoint": checkpoint(binding), "dispatch": False}
    if journal["retired"] and action != "status":
        raise ValueError("the original Oda shopping register was permanently retired")
    if "authorized_addresses" in request:
        account = cart.account_fingerprint(request["authorized_addresses"], journal["ledger"]["key"])
        if journal["account"] is not None and not hmac.compare_digest(journal["account"], account):
            raise ValueError("the shopping file belongs to a different authorized Oda account or address")
    else:
        account = None
    if operation in journal.get("planning_receipts", {}):
        return planning_command(state, binding, version, data, journal, operation, request, stdin, stdout)
    if operation in journal.get("order_reports", {}):
        return order_eligibility(state, binding, version, data, journal, operation, request, plugin, stdin, stdout)
    if operation in journal.get("planning_reviews", {}) or action in {"begin_planning_review", "confirm_planning_review"}:
        return planning_review(state, binding, version, data, journal, operation, request, stdin, stdout)
    if action in {"begin_order_eligibility", "observe_order_eligibility"}:
        return order_eligibility(state, binding, version, data, journal, operation, request, plugin, stdin, stdout)
    if action in {"checkpoint_planning", "restore_planning"}:
        return planning_command(state, binding, version, data, journal, operation, request, stdin, stdout)
    if ((action.startswith("begin") or action == "restore_menu") and operation not in journal["history"]
            and (current or {}).get("operation_id") != operation and len(encoded(journal)) > MAX_ARCHIVE_BYTES):
        raise ValueError("the shopping register is full; finish the current operation before retiring the file")
    with hosted_oda_menu.registered_source(journal["planning_source"], journal.get("planning_checkpoint")):
        return advance(state, binding, version, data, journal, operation, request, account, plugin, build, stdin, stdout)


def advance(state, binding, version, data, journal, operation, request, account, plugin, build, stdin, stdout):
    before = encoded(journal)
    result = cart.run(state, None, operation, request, plugin, build,
                      library_transaction=ShoppingTransaction(journal, binding["file"]))
    if request["action"] == "begin_menu" and "hosted_request" in result:
        source = journal["ledger"]["current"]["menu"]["source"]
        witness_planning_context(journal, source)
        proof = journal.get("planning_checkpoint")
        if proof and hosted_oda_menu.planning_context_digest(proof) != hosted_oda_menu.planning_context_digest(source):
            journal["planning_checkpoint_stale"] = True
    if account is not None and journal["account"] is None:
        journal["account"] = account
    changed = encoded(journal) != before
    grants = result.get("dispatch") is True or result.get("owner_handoff_ready") is True
    if grants and not changed:
        raise ValueError("an Oda shop action requires a new verified Library publication")
    if changed:
        publish(state, binding, journal, version, stdin, stdout)
    else:
        remember(state, binding, journal, version, data)
    if grants:
        expires = (result["owner_handoff_admit_by"] if result.get("owner_handoff_ready")
                   else result["hosted_request"]["expires_at"])
        if cart.now() >= hosted_oda.response_time(expires):
            current = journal["ledger"]["current"]
            frame = current.get("frame", {})
            if (current["status"] in cart.WRITE_PHASES and frame.get("tool") == "manipulate_cart"
                    and frame == result.get("hosted_request")):
                # Only the unique original publisher knows its cart permit
                # never reached the host. A second conditional replacement
                # must win before allowing a new, independently observed frame.
                expired = current.pop("frame")
                current["withdrawn_before_release"] = {"frame_id": expired["frame_id"], "expires_at": expires}
                if current["status"] == "awaiting_add_response":
                    current.pop("add_write_generation", None)
                current["status"] = "baseline_verified" if current["status"] == "awaiting_add_response" else "added"
                publish(state, binding, journal, binding["version"], stdin, stdout)
            result = cart.status_view(current)
            result["notice"] = "permit_expired_before_release"
    return {**result, "library_version": binding["version"], "library_checkpoint": checkpoint(binding),
            "library_retired": journal["retired"]}

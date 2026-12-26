#!/usr/bin/env python3
"""Call one installed household tool in a foreground process."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import uuid

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE))

import cli
import install
import installed_dots
from dots_onboarding import ODA_PAIR_BUSY, ODA_RECIPE_BIND, ODA_RECIPE_SEARCH, preference_question, store_readiness
from build_identity import read as read_build_identity, verify_release_layout
from rpc_client import ServiceError
from runtime_ownership import OwnershipLockTimeout, file_lock


TOOLS = frozenset({"health", "status", "setup", "profile", "recipes", "menu", "shopping_list",
                   "feedback", "recipe_delivery", "recipe_pack", "schedule", "products", "catalog"})
DUET_TOOLS = TOOLS | {"recurring"}
DUET_DELIVERY = {"status", "lookup", "get", "read", "export_pdf", "copy_pdf"}
RECEIPT_LIMIT = 8 * 1024 * 1024


def chatgpt_store_setup(name, url):
    if name == "Oda":
        existing = ("Read tools.oda_recipe_source in the planning home first. If verified, reuse its hosted_home "
                    "and plugin_id. If a hosted Oda home is already known, reopen its installed tools for its plugin_id. ")
    else:
        existing = "Check tools.native_mathem first. Reopen an enrolled household using its existing registration. "
    return (f"Use the owner's language. {existing}Check this Dot for a usable {name} connection. Reuse it if present. "
            f"If installed in ChatGPT but unavailable here, help the owner enable it for this Dot. If missing, guide them in "
            f"their usual ChatGPT window: open Plugins (Apps on some accounts), choose + → Add custom MCP server, "
            f"enter the name {name}, a short description such as 'Grocery shopping with {name}', and server URL "
            f"{url}. Choose OAuth if offered. Review the requested access and create the plugin. Sign in privately "
            f"at {name}, approve access, review the discovered tools and finish installing. Then enable {name} for "
            f"this Dot and return here. If adding a custom server is disabled, report the restriction shown by "
            f"ChatGPT. For first enrollment, use the exact entry ID from this attached app's trusted host metadata "
            f"when exposed, or reuse its previously supplied details link. A tool name or a successful cart read "
            f"alone gives no entry ID. Only if the ID is still missing, ask once for the installed app's details "
            f"link from Plugins (a chatgpt.com/plugins/plugin_… link or the desktop app://-/plugins/dev-… link). "
            f"If the {name} website challenges sign-in during setup or checkout, hand the owner that exact cloud tab. Name "
            f"the Dot's browser and ask them to sign in privately there, check that their delivery addresses "
            f"page opens, then choose Return control. After any confirmation, including 'I signed in', check who "
            f"has control. If the owner still has it, ask only for Return control. Then read the same tab and "
            f"compare the signed-in account with the attached {name} app through "
            f"the installed flow. Resume the original step. Ask again only if that tab still shows sign-in. "
            f"Local Chrome and the store app have separate sessions.")


ODA_CONNECTION_GUIDE = (chatgpt_store_setup("Oda", "https://oda.com/mcp") +
                        " Follow 'Oda cart reads' in guides.dots to verify the separate installed Oda home and "
                        "link its cart receipt to the planning home. The app can read the cart first. Before "
                        "changing the cart or checking out, verify the same Oda account and cart in the Dot's "
                        "cloud browser. Ask the owner to sign in privately there if needed. For an existing cart, "
                        "reopen its original journal using shopping_storage.next_action when provided.")
STORE_GUIDES = {
    "oda": ODA_CONNECTION_GUIDE,
    "meny": ("Open native_meny in tools. Use the public catalog for browsing or connect the owner's signed-in MENY "
             "cloud browser for shopping. Follow the MENY enrollment in guides.dots and verify the designated cart."),
    "mathem": (chatgpt_store_setup("Mathem", "https://www.mathem.se/mcp") +
               " Check the selected Mathem tab in the Dot's cloud browser and reuse its signed-in session. "
               "For first enrollment, open https://www.mathem.se/ there if no Mathem tab is selected. "
               "Ask the owner to sign in privately there only if Mathem requires it. "
               "Follow tools.native_mathem to verify the Swedish account, cart and signed-in browser. "
               "Continue Mathem planning and shopping in its initialized household. On scratch use the private "
               "Library register before the first native call, including status. Mathem checkout uses SEK and a saved card."),
    "none": "Continue planning and showing shopping lists without a retailer account. A store can be connected later.",
}


def request_id(value):
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except (AttributeError, ValueError):
        pass
    raise argparse.ArgumentTypeError("request ID must be a canonical UUID")


def original_path(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("the original installation must contain private, owned household files")


def library_registration(path):
    if path is None:
        return None
    from hosted_oda_library import HEX

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_size not in (64, 65)):
            raise ValueError("use the original private, owned registration key file")
        raw = stream.read(66).removesuffix(b"\n")
    if len(raw) != 64 or not raw.isascii() or not HEX.fullmatch(raw.decode("ascii")):
        raise ValueError("the private registration key file must contain the original 64 hexadecimal characters")
    return raw.decode("ascii")


def shopping_commands(command, *, menu):
    commands = {
        "cart_write_command": command,
        "delivery_reservation_command": command,
        "delivery_reservation_start": "begin_delivery",
        "checkout_handoff_start": "begin_checkout",
        "checkout_saved_card_start": "begin_saved_card_checkout",
        "checkout_vipps_start": "begin_vipps_checkout",
        "checkout_vipps_retry": "prepare_vipps_retry",
        "order_vipps_addition_start": "begin_vipps_addition",
        "order_reduction_start": "begin_order_reduction",
        "order_delivery_move_start": "begin_order_move",
    }
    if menu:
        commands.update(menu_shopping_command=command, menu_shopping_start="begin_menu",
                        menu_shopping_selection="selected_requirement_ids",
                        menu_shopping_price_review="review_cart_prices",
                        menu_shopping_restore="restore_menu", menu_comparison_mode="compare")
    return commands


def library_shopping_discovery(state, build=None):
    from dots_onboarding import ODA_FIRST_SHOPPING_SETUP, ODA_LIBRARY_UPGRADE, ODA_LIBRARY_WITHOUT_MENU
    from hosted_oda_cart import GENERATION_NAME, LIBRARY_BINDING, read_private
    import hosted_oda_library
    import hosted_oda_library_cart as shopping

    path = state / LIBRARY_BINDING
    marker = state / GENERATION_NAME
    if not os.path.lexists(path):
        if os.path.lexists(marker):
            recovery = {"cart_write_unavailable": "Recover the original Oda registration before opening a cart"}
            witness = read_private(marker)
            if isinstance(witness, dict) and "library_shopping_file" in witness:
                recovery["library_shopping_recovery"] = "library-shopping-bind"
            return recovery
        return {"cart_write_unavailable": "Use a registered Library file or retained state under /workspace/shared",
                "library_cart_setup": "library-bind", "library_cart_seed": hosted_oda_library.SEED,
                "library_cart_scope": "one fixed product in an exclusive empty cart, add then remove",
                "library_shopping_setup": "library-shopping-bind", "library_shopping_seed": shopping.SEED,
                "library_shopping_setup_guidance": (
                    "No registration is visible here. If scratch was replaced, recover the original journal first. "
                    + ODA_FIRST_SHOPPING_SETUP)}
    binding = read_private(path)
    if not isinstance(binding, dict):
        return {"cart_write_unavailable": "Recover the original supported Oda shopping registration"}
    if binding.get("format") == shopping.FORMAT:
        recovery = {"cart_write_unavailable": "Verify the original private Oda file and its registration",
                    "library_shopping_recovery": "library-shopping-bind"}
        if (not isinstance(binding.get("file"), str) or not hosted_oda_library.FILE_ID.fullmatch(binding["file"])
                or not all(isinstance(binding.get(k), str) and hosted_oda_library.HEX.fullmatch(binding[k])
                           for k in ("registration", "connection"))
                or not hosted_oda_library.valid_program(binding.get("program"))
                or type(binding.get("version")) is not int or binding["version"] < 0
                or type(binding.get("retired")) is not bool or type(binding.get("planning_source_bound")) is not bool):
            return recovery
        if binding["version"] > 0 and (not isinstance(binding.get("digest"), str)
                                       or not hosted_oda_library.HEX.fullmatch(binding["digest"])):
            return recovery
        if os.path.lexists(marker) and read_private(marker) != shopping.ownership_marker(binding):
            return recovery
        if not binding["version"]:
            return {"library_shopping_setup": "library-shopping-bind", "library_shopping_interrupted": True}
        if not os.path.lexists(marker):
            return recovery
        if build is not None and binding["program"] != shopping.program_identity(build):
            if binding["retired"]:
                return {"library_shopping_retired": True,
                        "cart_write_unavailable": "Open historical receipts on the original published build."}
            return {"cart_write_unavailable": ODA_LIBRARY_UPGRADE,
                    "library_shopping_upgrade": "library-shopping-upgrade"}
        discovered = {"library_shopping_command": "library-shopping", "library_shopping_retired": binding["retired"],
                      "planning_source_bound": binding["planning_source_bound"]}
        if not binding["retired"]:
            discovered.update(shopping_commands("library-shopping", menu=binding["planning_source_bound"]))
            discovered["order_eligibility_start"] = "begin_order_eligibility"
            if binding["planning_source_bound"]:
                discovered.update(planning_checkpoint_action="checkpoint_planning", planning_restore_action="restore_planning")
                discovered["planning_review_start"] = "begin_planning_review"
            else:
                discovered["saved_menu_guidance"] = ODA_LIBRARY_WITHOUT_MENU
        return discovered
    if "format" in binding:
        return {"cart_write_unavailable": "Recover the original supported Oda shopping registration"}
    discovered = {"cart_write_unavailable": "Use this household's original one-product Library register",
                  "library_cart_scope": "one fixed product in an exclusive empty cart, add then remove"}
    if binding["version"]:
        discovered.update(library_cart_command="library-cart", library_cart_retired=binding["retired"])
    else:
        discovered["library_cart_setup"] = "library-bind"
    return discovered


def hosted_shopping_discovery(state, build=None):
    from hosted_oda_cart import GENERATION_NAME, LIBRARY_BINDING, in_dot_workspace, read_private

    workspace = in_dot_workspace(state) and not os.path.lexists(state / LIBRARY_BINDING)
    if workspace and os.path.lexists(state / GENERATION_NAME):
        witness = read_private(state / GENERATION_NAME)
        workspace = isinstance(witness, dict) and witness.keys() == {"key", "write_generation"}
    return shopping_commands("hosted-cart", menu=True) if workspace else library_shopping_discovery(state, build)


def receipt_directory(state, *, create=False):
    from on_demand import _sync_directory

    directory = state / "foreground-calls"
    marker = state / ".foreground-receipts.json"
    binding = directory / "ledger.json"
    present = os.path.lexists(directory)
    if present:
        original_path(directory, directory=True)
    phase, ledger_id = None, None
    if os.path.lexists(marker):
        original_path(marker)
        metadata = install.bounded_json(marker)
        if not isinstance(metadata, dict):
            raise ValueError("original foreground receipt ledger metadata is invalid")
        phase, ledger_id = metadata.get("phase"), request_id(metadata.get("ledger_id", ""))
        if phase not in {"initializing", "ready"} or (phase == "ready" and not os.path.lexists(binding)):
            raise ValueError("original foreground receipt ledger is missing; recover it before continuing")
    if os.path.lexists(binding):
        original_path(binding)
        if not ledger_id or install.bounded_json(binding) != {"ledger_id": ledger_id}:
            raise ValueError("original foreground receipt ledger binding changed")
    if create and phase != "ready":
        if not ledger_id:
            ledger_id = str(uuid.uuid4())
            install.write_json(marker, {"phase": "initializing", "ledger_id": ledger_id})
        if not present:
            directory.mkdir(mode=0o700)
            _sync_directory(state)
        install.write_json(binding, {"ledger_id": ledger_id})
        install.write_json(marker, {"phase": "ready", "ledger_id": ledger_id})
    return directory


def read_receipt(directory, identifier):
    path = directory / f"{identifier}.json"
    if not os.path.lexists(path):
        return None
    original_path(path)
    record = install.bounded_json(path, RECEIPT_LIMIT)
    if not isinstance(record, dict) or record.get("request_id") != identifier or record.get("format") != 1:
        raise ValueError("foreground receipt does not match its original request ID")
    return record


def replay_value(value):
    """A historical response cannot grant a native send a second time."""
    if isinstance(value, list):
        return [replay_value(item) for item in value]
    if isinstance(value, dict):
        result = {key: replay_value(item) for key, item in value.items()}
        if value.get("dispatch") is True:
            result.update(dispatch=False, next="Reconcile the original native dispatch using its token.")
        return result
    return value


def output_matches(result, *, original_identity=None):
    from recipe_assets import ASSET_ID

    expected = result.get("sha256")
    if expected is None and result.get("image_status") == "available" and result.get("content_type") == "image/jpeg":
        asset_id = (result.get("image") or {}).get("asset_id")
        match = ASSET_ID.fullmatch(asset_id) if isinstance(asset_id, str) else None
        expected = match[1] if match else None
    fd = os.open(result["output_path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if [info.st_dev, info.st_ino] == original_identity:
            raise ValueError("use the recipient download, separate from the original PDF export")
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and info.st_size == result.get("bytes") and 0 < info.st_size <= 32 * 1024 * 1024
                and hashlib.file_digest(file, "sha256").hexdigest() == expected)


def receipt_view(record, identifier):
    if record is None:
        return {"ok": False, "status": "not_found", "request_id": identifier}, 1
    receipt = {"request_id": identifier, "receipt_build": record["build"], "replayed": True}
    if record.get("target"):
        receipt["original_target"] = record["target"]
    if "response" not in record:
        if frame := record.get("duet_read"):
            from hosted_oda import response_time

            live = datetime.now(timezone.utc) < response_time(frame["expires_at"])
            return {**receipt, "ok": False, "status": "store_read_pending" if live else "store_read_expired",
                    **({"read": frame, "dispatch": False} if live else {}),
                    "recovery": "Complete the original read if you have its fresh observation. Otherwise start a new read."}, 1
        if record.get("hosted_read"):
            from hosted_oda import response_time

            if datetime.now(timezone.utc) >= response_time(record["hosted_read"]["expires_at"]):
                return {**receipt, "ok": False, "status": "hosted_read_expired",
                        "recovery": "Use a new request ID for a fresh read."}, 1
        return {**receipt, "ok": False, "status": "incomplete",
                "operation": record["operation"], "action": record["action"],
                "recovery": "Inspect the original operation before any retry."}, 1
    response = replay_value(record["response"])
    result = response.get("result") or {}
    if response.get("status") in {"store_read_observed", "owner_handoff"}:
        if response["status"] == "owner_handoff":
            response["next"] = ("This historical handoff does not authorize another action. "
                                "Check the original merchant cart, delivery, order and payment. "
                                "Reconcile any pending or unclear outcome before preparing a new attempt.")
        return {**response, **receipt, "status": "historical_" + response["status"]}, record["exit_code"]
    if record.get("operation") == "catalog" and result.get("scope") == "public_catalog":
        return {**response, **receipt, "status": "historical_public_catalog"}, record["exit_code"]
    if result.get("output_path"):
        try:
            if output_matches(result):
                return {**response, **receipt}, record["exit_code"]
        except OSError:
            pass
        recovery = ("Use recipe_delivery copy_pdf with historic_file.export_id and a new output path."
                    if record.get("action") in {"export_pdf", "copy_pdf"}
                    else "Export the same frozen part to a new path with a new read-only request.")
        return {**receipt, "ok": False, "status": "output_unavailable", "historic_file": result,
                "recovery": recovery}, 1
    return {**response, **receipt}, record["exit_code"]


def validate_request(request, *, operations=TOOLS):
    if request["operation"] not in operations or any(key.startswith("_") for key in request):
        raise ValueError("use a discovered public operation and public arguments only")
    action = request.get("action")
    if action is not None and not isinstance(action, str):
        raise ValueError("action must be text")
    if request["operation"] == "products" and action != "record_ingredients":
        raise ValueError("the no-store products operation supports record_ingredients")
    if request["operation"] == "catalog":
        from meny_public import validate

        validate(request)


def validate_duet_request(request):
    validate_request({**request, "response_view": request.get("response_view", "agent")}, operations=DUET_TOOLS)
    operation, action = request["operation"], request.get("action")
    if operation == "recipe_delivery":
        if action is not None and action not in DUET_DELIVERY:
            raise ValueError("Duet supports recipe export and existing delivery receipts. Open the original sender for delivery actions.")
    if operation == "schedule" and action not in (None, "show"):
        raise ValueError("Set a planning reminder in Duet and use schedule show to read the household's preferences.")


def delivery_acknowledgement(directory, app, arguments, received_file):
    job = app.handle({"operation": "recipe_delivery", "action": "get",
                      "job_id": arguments.get("job_id"), "part_id": arguments.get("part_id")})
    parts = job.get("parts", ())
    if len(parts) != 1:
        raise ValueError("use the exact original delivery part")
    part = parts[0]
    if part["channel"] != "chat" or part["kind"] != "pdf":
        if received_file is not None:
            raise ValueError("a downloaded file is only needed for a chat PDF receipt")
        return arguments
    if received_file is None:
        if part["status"] == "accepted" and part.get("receipt") == arguments.get("evidence"):
            return arguments
        raise ValueError("verify the PDF downloaded from the intended conversation with --received-delivery-file")
    evidence = arguments.get("evidence")
    fields = {"destination", "transport", "receipt", "export_request_id"}
    if not isinstance(evidence, dict) or evidence.get("transport") not in ("native_attachment", "private_link"):
        raise ValueError("the original chat attachment or private file-link receipt is required")
    if evidence["transport"] == "private_link":
        fields.add("owner_only")
    if (set(evidence) != fields or evidence.get("owner_only", True) is not True
            or evidence["destination"] != job["destinations"]["chat"]):
        raise ValueError("verify the actual delivery to the exact original conversation and private link access")
    receipt = evidence["receipt"]
    if not isinstance(receipt, str) or not 1 <= len(receipt) <= 400 or not receipt.isprintable() or not receipt.strip():
        raise ValueError("use a bounded host receipt for the actual attachment or message")
    export = read_receipt(directory, request_id(evidence["export_request_id"])) or {}
    frozen = (export.get("response") or {}).get("result") or {}
    if ((export.get("operation"), export.get("action")) != ("recipe_delivery", "read")
            or export.get("target") != {key: arguments.get(key) for key in ("job_id", "part_id")}
            or (frozen.get("bytes"), frozen.get("sha256")) != (part["bytes"], part["sha256"])
            or "output_identity" not in export):
        raise ValueError("use the retained foreground export receipt for the exact frozen PDF")
    if Path(frozen["output_path"]).resolve() == received_file.resolve():
        raise ValueError("use the recipient download, separate from the original PDF export")
    if received_file.resolve().is_relative_to((app.store.directory / "recipe-deliveries").resolve()):
        raise ValueError("use the recipient download from outside the household's frozen delivery files")
    proof = {"output_path": received_file, "bytes": part["bytes"], "sha256": part["sha256"]}
    if not output_matches(proof, original_identity=export["output_identity"]):
        raise ValueError("the received PDF bytes differ from the original frozen part")
    return {**arguments, "evidence": f"host-attested {evidence['transport']} {receipt} | downloaded PDF sha256:{part['sha256']}"}


def duet_pdf(directory, identifier, request, output, app):
    from menu_planning import exact_menu, menu_ref
    from recipe_assets import RecipeAssets, read_local_file
    from recipe_delivery import render_menu, render_pdf
    from delivery_operations import MAX_FILE
    from core import HouseholdError

    if output is None:
        raise ValueError("Pass --delivery-output with a new task output file.")
    fields = {"operation", "action", "response_view"}
    exports = app.store.directory / "duet-exports"
    if request["action"] == "export_pdf":
        if request.keys() != fields | {"menu_ref"}:
            raise ValueError("Export the exact menu_ref from menu get.")
        menu = exact_menu(app.store.read(), request["menu_ref"])
        assets = RecipeAssets(app.store.directory / "recipe-assets")
        body = render_pdf(render_menu(menu, assets, images=True))
        if not 0 < len(body) <= MAX_FILE or not body.startswith(b"%PDF-"):
            raise ValueError("The menu PDF is invalid or exceeds the supported export size.")
        exports.mkdir(mode=0o700, exist_ok=True)
        original_path(exports, directory=True)
        with (exports / f"{identifier}.pdf").open("xb") as target:
            target.write(body)
            target.flush()
            os.fsync(target.fileno())
        metadata = {"export_id": identifier, "menu_ref": menu_ref(menu), "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(), "content_type": "application/pdf",
                    "filename": "menu.pdf", "sent": False}
    else:
        if request.keys() != fields | {"export_id"}:
            raise ValueError("Use the original saved PDF's export_id.")
        original = request_id(request["export_id"])
        receipt = read_receipt(directory, original) or {}
        if receipt.get("action") != "export_pdf" or not receipt.get("response", {}).get("ok"):
            raise ValueError("The original successful Duet PDF export was not found.")
        metadata = {key: value for key, value in receipt["response"]["result"].items() if key != "output_path"}
        original_path(exports, directory=True)
        body = read_local_file(exports, f"{original}.pdf", maximum=MAX_FILE)
        if len(body) != metadata["bytes"] or hashlib.sha256(body).hexdigest() != metadata["sha256"]:
            raise HouseholdError("The original export failed its checksum.")
    with output.open("xb") as target:
        target.write(body)
        target.flush()
        os.fsync(target.fileno())
    return {**metadata, "output_path": str(output.absolute())}


def call(directory, identifier, request, outputs, make_application, build, *, received_file=None,
         oda_status=None, mathem_status=None, duet=False):
    from service import HouseholdError, validate_request_value

    (validate_duet_request if duet else validate_request)(request)
    validate_request_value(request)
    delivery_accepted = (request["operation"] == "recipe_delivery" and request.get("action") in {"ack", "reconcile"}
                         and request.get("outcome") == "accepted")
    if received_file is not None and (not delivery_accepted or any(outputs.values())):
        raise ValueError("--received-delivery-file requires an accepted chat PDF receipt and no output arguments")
    binding = {"request": request, "outputs": {name: str(path.absolute()) for name, path in outputs.items() if path}}
    if received_file is not None:
        binding["received_delivery_file"] = str(received_file.absolute())
    encoded = json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    record = read_receipt(directory, identifier)
    if record is not None:
        if record["input_sha256"] != digest:
            raise ValueError("request ID belongs to a different input")
        return receipt_view(record, identifier)

    public_catalog = request["operation"] == "catalog"
    app = None if public_catalog else make_application()
    target = {key: request[key] for key in ("recipe_ref", "menu_ref", "job_id", "part_id", "request_id", "idempotency_key")
              if key in request}
    record = {"format": 1, "request_id": identifier, "input_sha256": digest,
              "operation": request["operation"], "action": request.get("action"), "target": target,
              "build": {key: build.get(key) for key in ("source_commit", "release_tag", "source_modified")}}
    path = directory / f"{identifier}.json"
    install.write_json(path, record)

    def send(operation, **arguments):
        try:
            if public_catalog:
                from meny_public import read

                return read({"operation": operation, **arguments})
            if operation == "menu" or (operation == "recipes" and arguments.get("action") == "discover"):
                arguments.setdefault("interactive", True)
            if delivery_accepted:
                arguments = delivery_acknowledgement(directory, app, arguments, received_file)
            if (operation == "setup" and app.provider == "none" and arguments.get("action") == "apply"
                    and arguments.get("keep_current") is False and isinstance(arguments.get("changes"), dict)
                    and arguments["changes"].keys() == {"store_choice"}):
                arguments["action"] = "select_store"
                arguments["store_choice"] = arguments.pop("changes")["store_choice"]
                arguments.pop("keep_current")
            if operation == "setup" and app.provider == "none" and arguments.get("action") == "apply":
                arguments["review_store_choice"] = True
                if duet:
                    arguments["_keep_store_unselected"] = True
            result = app.handle({"operation": operation, **arguments})
            if (operation in {"setup", "status"} or result.get("configuration_required")) and app.provider == "none":
                state = app.store.read()
                setup = result.get("setup") or state["setup"]
                guide = result.get("guide")
                if duet:
                    from duet_store import owner_setup_steps, setup_guides

                    guides = setup_guides()
                    store = setup.get("store_choice")
                    connection = {None: "not_selected", "none": "skipped"}.get(store, "unverified")
                    guidance = guides.get(store) or ("Keep planning with the saved household. If the owner wants store "
                                                      "features, ask which retailer to use or whether to continue without one.")
                    result["store_readiness"] = {"selected_store": store, "connection": connection,
                                                 "shopping": "owner_handoff" if connection == "unverified" else "shopping_list",
                                                 "owner_steps": owner_setup_steps(store),
                                                 "next": guidance}
                    if isinstance(guide, dict):
                        guide["store_connections_on_duet"] = guides
                    if operation == "setup":
                        result["next"] = " ".join(filter(None, ("For retailer steps, use store_readiness.next.", result.get("next"))))
                else:
                    if isinstance(guide, dict) and (operation == "setup" or result.get("configuration_required")):
                        guide["oda_on_this_dot"] = ODA_CONNECTION_GUIDE
                        guide["store_connections_on_this_dot"] = STORE_GUIDES.copy()
                    result["store_readiness"] = store_readiness(setup, oda_status, mathem_status,
                                                               oda_recipes_enabled=state["profile"]["recipes"]["sources"]["oda"])
                if not duet and result["store_readiness"]["connection_check"].get("pairing") == "busy" and "guide" in result:
                    result["guide"]["oda_on_this_dot"] = ODA_PAIR_BUSY
                    result["guide"]["store_connections_on_this_dot"]["oda"] = ODA_PAIR_BUSY
                if result.get("configuration_required") and result["current"].get("store_choice") is not None:
                    result["question"] = preference_question(result["current"], state["schedule"])
                changes = arguments.get("changes") or {}
                chose_oda = operation == "setup" and (changes.get("store_choice") == "oda" or
                            arguments.get("action") == "select_store" and arguments.get("store_choice") == "oda")
                if (not duet and setup.get("store_choice") == "oda" and (chose_oda or result.get("configuration_required"))
                        and not state["profile"]["recipes"]["sources"]["oda"] and not setup.get("oda_recipes_reviewed")):
                    offer = "Would you like to include Oda recipes in your meal plans? They are currently off."
                    answer = "Record the answer with setup apply, keep_current=false and changes.recipe_sources.oda set to true or false."
                    result["question"] = " ".join(filter(None, (result.get("question"), offer)))
                    result["next"] = " ".join(filter(None, (result.get("next"), answer)))
                if operation == "setup" and arguments.get("action") == "apply":
                    current = result["current"]
                    if "people" in changes and "portions" not in changes and current["people"] != current["portions"]:
                        servings = (f"Dinner servings are still set to {current['portions']}. "
                                    f"Keep that count or plan for all {current['people']} household members?")
                        result["question"] = " ".join(filter(None, (result.get("question"), servings)))
                if operation == "status":
                    result["integration"]["scope"] = "Store-free planning home. See store_readiness for the selected retailer."
            if (operation == "recipe_delivery" and arguments.get("action") == "read"
                    and "data_base64" in result and outputs.get("delivery_output") is None):
                raise ValueError("use --delivery-output to transfer a frozen attachment")
            return result
        except (HouseholdError, TypeError, ValueError, OverflowError, UnicodeError, RecursionError) as exc:
            raise ServiceError(str(exc), outcome="unknown" if getattr(exc, "outcome_unknown", False) else None) from exc

    if duet and request["operation"] == "recipe_delivery" and request.get("action") in {"export_pdf", "copy_pdf"}:
        from core import HouseholdError

        try:
            if outputs["image_output"] is not None:
                raise ValueError("A PDF export requires --delivery-output only.")
            output = duet_pdf(directory, identifier, request, outputs["delivery_output"], app)
            response, code = {"ok": True, "result": output}, 0
        except (HouseholdError, ValueError, OSError, TypeError, argparse.ArgumentTypeError) as exc:
            response, code = {"ok": False, "error": str(exc)}, 1
    else:
        response, code = cli.perform(request, send, **outputs)
    if code == 0 and outputs.get("delivery_output") is not None:
        info = outputs["delivery_output"].stat(follow_symlinks=False)
        record["output_identity"] = [info.st_dev, info.st_ino]
    if len(json.dumps(response, allow_nan=False, ensure_ascii=False).encode()) > cli.MAX_INPUT:
        raise ValueError("foreground response exceeded its byte limit; inspect the original receipt")
    record.update(response=response, exit_code=code)
    install.write_json(path, record)
    return {**response, "request_id": identifier, "receipt_build": record["build"]}, code


def hosted_call(directory, identifier, request, plugin, build, *, selection=None):
    import hosted_oda

    tool, arguments = selection or hosted_oda.tool_request(request)
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, allow_nan=False).encode()).hexdigest()
    record = read_receipt(directory, identifier)
    if record is not None:
        if record.get("hosted_read", {}).get("plugin_id") != plugin:
            raise ValueError("request does not belong to this hosted Oda installation")
        expected = record.get("input_sha256", digest if request == hosted_oda.CART_REQUEST else None)
        if digest != expected:
            raise ValueError("request ID belongs to a different input")
        return receipt_view(record, identifier)
    frame = hosted_oda.issue(plugin, tool, arguments)
    if (request["operation"], request["action"]) == ("delivery", "options"):
        from hosted_oda_options import date_reads

        frame.update(purpose="delivery_options", additional_reads=date_reads(frame))
    if request["operation"] == "orders" and request["action"] == "change_handoff":
        frame.update(purpose="change_handoff", additional_reads=[{"tool": "get_order", "arguments": arguments},
                     {"tool": "get_delivery_addresses", "arguments": {}}], browser_evidence_required=True)
    binding = {key: value for key, value in frame.items() if key not in ("arguments", "additional_reads")}
    binding["arguments_sha256"] = hosted_oda.arguments_digest(arguments)
    if tool == "product_search" and request.get("include_previously_bought") is True:
        binding["include_previously_bought"] = True
    record = {"format": 1, "request_id": identifier, "operation": request["operation"], "action": request["action"],
              "input_sha256": digest,
              "hosted_read": binding, "runtime_sha256": build["installed_runtime_sha256"],
              "source_sha256": build["source_sha256"],
              "build": {key: build.get(key) for key in ("source_commit", "release_tag", "source_modified")}}
    install.write_json(directory / f"{identifier}.json", record)
    frame["reply_result_field"] = hosted_oda.PAYLOAD_FIELDS[tool]
    if tool == "get_cart":
        if frame.get("purpose") == "delivery_options":
            frame["reply_projection"] = {"cart": ["url", "deliverySlot"],
                                        "deliverySlot": ["id", "name", "cutoffTime", "expireAt"],
                                        "delivery_reads": ["read_id", "plugin_id", "tool", "arguments", "observed_at", "delivery"]}
        else:
            frame["reply_projection"] = {"cart": sorted(hosted_oda.CART_FIELDS)}
    return {"ok": True, "status": "awaiting_hosted_read", f"{request['operation']}_read": False, "hosted_request": frame,
            "request_id": identifier, "receipt_build": record["build"]}, 0


def hosted_complete(directory, identifier, reply, plugin, build):
    import hosted_oda

    record = read_receipt(directory, identifier)
    frame = (record or {}).get("hosted_read", {})
    if (not record or frame.get("plugin_id") != plugin
            or record.get("runtime_sha256") != build["installed_runtime_sha256"]
            or record.get("source_sha256") != build["source_sha256"]
            or record["build"].get("source_commit") != build.get("source_commit")):
        raise ValueError("use the original hosted Oda request and its installed build")
    if "response" in record:
        raise ValueError("the original hosted Oda read already ended; use receipt to inspect it")
    response = hosted_oda.complete(frame, reply)
    ending = {**response, "request_id": identifier, "receipt_build": record["build"]}
    if len(json.dumps(ending, ensure_ascii=False, allow_nan=False).encode()) > cli.MAX_INPUT:
        raise ValueError("hosted Oda response exceeded the output limit")
    code = 0 if response["ok"] else 1
    if code == 0 and frame["tool"] == "recipe_search":
        # The planning home may present this public catalog page for import.
        # Keep private search terms and result contents out of the receipt.
        record["recipe_catalog_sha256"] = hosted_oda.arguments_digest(response["result"])
    if code == 0:
        receipt = {"ok": True, "status": "historical_" + response["status"], "observed_at": response["observed_at"],
                   "evidence": response["evidence"], "next": "Make a new request for a current result."}
    else:
        receipt = response
    frame.pop("arguments", None)
    frame.pop("include_previously_bought", None)
    record.update(response=receipt, exit_code=code)
    install.write_json(directory / f"{identifier}.json", record)
    return ending, code


def duet_store_command(directory, identifier, value, action, app, build):
    from core import HouseholdError
    from duet_checkpoints import encode
    import duet_store
    import oda_responses

    def reply_digest():
        # Old receipts verify the original reply verbatim. New Oda receipts
        # bind every other observation field without encoding purchase history.
        reply = value
        if record.get("reply_scope") == "oda_without_history" and "result" in value:
            reply = {**value, "result": oda_responses.without_purchase_markers(value["result"])}
        return hashlib.sha256(encode(reply)).hexdigest()

    record = read_receipt(directory, identifier)
    path = directory / f"{identifier}.json"
    if action == "store":
        if not isinstance(value.get("operation"), str):
            raise ValueError("Use a discovered retail operation.")
        digest = hashlib.sha256(encode(value)).hexdigest()
        if record is not None:
            if not record.get("duet") or record["input_sha256"] != digest:
                raise ValueError("Request ID belongs to a different input.")
            return receipt_view(record, identifier)
        record = {"format": 1, "duet": True, "request_id": identifier, "input_sha256": digest,
                  "operation": value["operation"], "action": value.get("action"),
                  "build": {key: build.get(key) for key in ("source_commit", "release_tag", "source_modified")}}
        try:
            if value["operation"] == "handoff":
                response = duet_store.handoff(value, app())
            else:
                record["duet_read"] = duet_store.start(value)
                record["source_sha256"] = build["source_sha256"]
                install.write_json(path, record)
                return {"ok": True, "status": "awaiting_store_read", "request_id": identifier,
                        "read": record["duet_read"], "dispatch": False}, 0
        except (HouseholdError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise ValueError("Invalid Duet store request. Use the discovered retailer scope and exact arguments.") from exc
    else:
        if not record or not (record.get("duet_read") or record.get("reply_sha256")):
            return {"ok": False, "status": "store_read_not_found", "request_id": identifier,
                    "next": "Find the original Duet store read before completing it."}, 1
        if "response" in record:
            if record["reply_sha256"] != reply_digest():
                raise ValueError("This read already has a different original observation.")
            return receipt_view(record, identifier)
        if record["source_sha256"] != build["source_sha256"]:
            raise ValueError("Open the program that issued the original read, or start a new read.")
        try:
            response = duet_store.complete(record["duet_read"], value)
        except (HouseholdError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise ValueError("The original store observation is incomplete or incompatible.") from exc
        frame = record.pop("duet_read")
        if frame["provider"] == "oda" and frame["transport"] == "connector":
            record["reply_scope"] = "oda_without_history"
        record["reply_sha256"] = reply_digest()
    response.update(request_id=identifier)
    code = 0 if response["ok"] else 1
    receipt = oda_responses.without_purchase_markers(response) if record.get("reply_scope") else response
    record.update(response=receipt, exit_code=code)
    install.write_json(path, record)
    return response, code


def execute(options):
    duet = getattr(options, "host", "dots") == "duet"
    if duet and (options.action not in {"tools", "call", "receipt", "store", "store-result"}
                 or getattr(options, "received_delivery_file", None) is not None):
        raise ValueError("Use the Duet checkpoint runner for the discovered tools and receipts.")
    if not duet and options.action in {"store", "store-result"}:
        raise ValueError("Open the original Duet household for these retailer tools.")
    if options.action == "call":
        request = cli.read_request(sys.stdin.buffer)
        request.setdefault("response_view", "agent")
    elif options.action in {"complete-hosted", "hosted-cart"}:
        from on_demand import _json

        data = sys.stdin.buffer.read(cli.MAX_INPUT + 1)
        if len(data) > cli.MAX_INPUT:
            raise ValueError("hosted Oda reply exceeds the size limit")
        reply = _json(data)
    elif options.action in {"store", "store-result"}:
        from on_demand import _json

        data = sys.stdin.buffer.read(cli.MAX_INPUT + 1)
        if len(data) > cli.MAX_INPUT:
            raise ValueError("Duet observation exceeds the size limit.")
        store_input = _json(data)
        if not isinstance(store_input, dict):
            raise ValueError("Use one JSON object for this Duet store command.")
    home = options.home.expanduser().resolve(strict=True)
    original_path(home, directory=True)
    inspecting_native_receipt = options.action in {"native-meny", "native-mathem"} and options.native_action == "receipt"
    # Recipe imports and menu planning often arrive together for one household.
    # A bounded wait admits each call only after the previous owner has exited.
    planning_call = options.action == "call" and request.get("operation") in {"recipes", "menu"}
    with file_lock(home / ".installer.lock", read_only=inspecting_native_receipt,
                   wait_seconds=15 if planning_call else 0):
        meta = install.completed_manifest(home)
        code_root = Path(meta["code_root"])
        selected = Path(meta["release"])
        prepared = options.action == "library-shopping-upgrade" and options.prepared_program is not None
        runner = install.read_program_preparation(home, meta, options.prepared_program) if prepared else selected
        if (meta["manager"] != "external" or meta["home"] != str(home)
                or (code_root / "current").resolve() != selected.resolve() or runner.resolve() != SOURCE
                or Path(sys.prefix).resolve() != SOURCE / "venv"):
            raise ValueError("use the selected external installation's current foreground runner and private home")
        if install.bounded_json(code_root / "owner.json").get("home") != str(home):
            raise ValueError("the selected program belongs to a different installation")
        verify_release_layout(SOURCE)
        import service

        build = service.BUILD_IDENTITY
        # read_program_preparation already verified the candidate against its receipt.
        expected = read_build_identity(runner) if prepared else meta.get("runtime_identity")
        if (build.get("identity_status") != "recorded" or not expected
                or any(build.get(key) != value for key, value in expected.items())):
            raise ValueError("running build failed installed runtime verification; inspect the original installation")
        settings = service.config(Path(meta["paths"]["config"]))
        plugin = install.hosted_oda_plugin(meta, settings)
        if duet and (settings["provider"] != "none" or plugin is not None):
            raise ValueError("Use the verified Duet planning household.")
        if options.action != "receipt" and settings["provider"] != "none" and plugin is None:
            raise ValueError("the foreground runner requires store-free or hosted Oda installation")
        if options.action == "complete-hosted" and plugin is None:
            raise ValueError("complete-hosted requires a hosted Oda installation")
        if options.action == "hosted-cart" and plugin is None:
            raise ValueError("hosted-cart requires a hosted Oda installation")
        if options.action in {"native-meny", "native-mathem"}:
            if plugin is not None:
                raise ValueError("open the native store runner from the original planning home")
            if not inspecting_native_receipt:
                from runtime_rollback import note_runtime_open
                note_runtime_open(Path(meta["paths"]["state"]))
            if options.action == "native-mathem":
                import dots_mathem
                import dots_mathem_library

                if options.native_action in dots_mathem_library.ACTIONS:
                    return dots_mathem_library.execute(home, options.native_action, build)
                return dots_mathem.execute(home, options.native_action)
            return installed_dots.launch(home, meta, SOURCE, build, options.native_action, options.root)
        if options.action == "meny-library-receipt":
            from clients.dots_meny_library import cold_receipt
            if plugin is not None:
                raise ValueError("read a native MENY receipt from a verified store-free installation")
            return cold_receipt(home, options.library_file_id, options.registration, options.request_id), 0
        if options.action == "call" and plugin is None:
            (validate_duet_request if duet else validate_request)(request)
        state = Path(meta["paths"]["state"])
        with install.data_ownership(meta):
            original_path(state, directory=True)
            original_path(state / "state.json")
            original_path(state / "recipes.sqlite3")
            directory = receipt_directory(state)
            if options.action == "oda-recipes-bind":
                import dots_oda_recipes
                try:
                    return dots_oda_recipes.bind(home, state, settings, build, options.hosted_home,
                                                 options.receipt, enable=options.enable_recipes), 0
                except dots_oda_recipes.HostedHomeBusy:
                    return {"ok": False, "status": "busy", "next": "After the hosted Oda command finishes, repeat "
                            "the same bind with its original home and cart read receipt."}, 1
            if options.action == "receipt":
                return receipt_view(read_receipt(directory, options.request_id), options.request_id)
            if options.action in {"library-bind", "library-cart", "library-shopping-bind", "library-shopping-upgrade",
                                  "library-shopping"}:
                if plugin is None:
                    raise ValueError("the Library cart requires the original hosted Oda installation")
                import hosted_oda_library
                if options.action == "library-bind":
                    hosted_oda_library.build_identity(build)
                    return hosted_oda_library.bind(state, options.library_file_id, options.registration, plugin,
                                                   sys.stdin.buffer, sys.stdout), 0
                if options.action == "library-shopping-upgrade":
                    import hosted_oda_library_cart
                    return hosted_oda_library_cart.upgrade(
                        state, options.library_file_id, library_registration(options.registration_file), plugin, build,
                        sys.stdin.buffer, sys.stdout, checkpoint_file=options.checkpoint_file), 0
                if options.action == "library-shopping-bind":
                    import hosted_oda_library_cart
                    if options.transfer_one_product and options.registration_file is None:
                        raise ValueError("provide a separately preserved private registration key file for this transfer")
                    return hosted_oda_library_cart.bind(
                        state, options.library_file_id, library_registration(options.registration_file), plugin, build,
                        sys.stdin.buffer, sys.stdout, planning_home=options.planning_home,
                        transfer_one_product=options.transfer_one_product, checkpoint_file=options.checkpoint_file), 0
                from on_demand import _json, _read_file
                original_path(options.input)
                invocation = _json(_read_file(options.input, cli.MAX_INPUT))
                backend = hosted_oda_library
                if options.action == "library-shopping":
                    import hosted_oda_library_cart as backend
                result = backend.run(state, options.request_id, invocation, plugin, build, sys.stdin.buffer, sys.stdout)
                return result, 0 if result["ok"] else 1
            if options.action == "tools":
                guides = {"dots": str(SOURCE / "docs/dots.md"), "reference": str(SOURCE / "docs/reference.md"),
                          "maintenance": str(SOURCE / "docs/maintenance.md"), "runtime": str(SOURCE / "docs/runtime.md")}
                if duet:
                    from duet_store import capabilities, setup_guides

                    guides.pop("dots")
                    guides["duet"] = str(SOURCE / "docs/duet.md")
                    return {"ok": True, "provider": "none", "household": settings["household"], "build": build,
                            "operations": sorted(DUET_TOOLS), "products_actions": ["record_ingredients"],
                            "recipe_delivery_actions": sorted(DUET_DELIVERY), "schedule_actions": ["show"],
                            "store_connections": setup_guides(), "retailers": capabilities(), "guides": guides,
                            "skill": str(SOURCE / "skill/SKILL.md")}, 0
                if plugin is not None:
                    from hosted_oda import TOOLS as ODA_TOOLS

                    discovered = {"ok": True, "provider": "oda", "household": settings["household"], "build": build,
                                  "transport": "hosted_mcp", "plugin_id": plugin, "operations": sorted(ODA_TOOLS),
                                  **{f"{op}_actions": sorted(actions) for op, actions in ODA_TOOLS.items()},
                                  "guides": guides, "skill": str(SOURCE / "skill/SKILL.md")}
                    shopping = hosted_shopping_discovery(state, build)
                    if shopping.get("cart_write_command") != "hosted-cart":
                        discovered["orders_actions"].remove("change_handoff")
                    discovered.update(shopping)
                    return discovered, 0
                from meny_public import ACTIONS as MENY_CATALOG_ACTIONS
                import dots_mathem_library
                import dots_oda_recipes

                source = dots_oda_recipes.pair_status(home, state, build)
                oda_guide = ODA_CONNECTION_GUIDE
                if source["status"] == "busy":
                    oda_guide = ODA_PAIR_BUSY
                else:
                    source.update(bind_command=ODA_RECIPE_BIND, discovery=ODA_RECIPE_SEARCH)
                return {"ok": True, "provider": "none", "household": settings["household"], "build": build,
                        "operations": sorted(TOOLS), "products_actions": ["record_ingredients"],
                        "oda_setup": oda_guide, "store_connections": {**STORE_GUIDES, "oda": oda_guide},
                        "oda_recipe_source": source,
                        "catalog": {"provider": "meny", "scope": "public_catalog", "actions": MENY_CATALOG_ACTIONS},
                        "native_meny": installed_dots.discovery(home, meta, SOURCE, build),
                        "native_mathem": dots_mathem_library.discovery(home, build),
                        "guides": guides, "skill": str(SOURCE / "skill/SKILL.md")}, 0

            if options.action == "complete-hosted":
                receipt = read_receipt(directory, options.request_id)
                if (receipt or {}).get("action") == "change_handoff":
                    from hosted_oda_cart import require_no_pending_write

                    require_no_pending_write(state)
                return hosted_complete(directory, options.request_id, reply, plugin, build)
            if options.action == "hosted-cart":
                import hosted_oda_cart

                directory = hosted_oda_cart.workspace_registry(state)
                return hosted_oda_cart.run(state, directory, options.request_id, reply, plugin, build), 0
            if plugin is not None:
                import hosted_oda

                if options.image_output or options.delivery_output or getattr(options, "received_delivery_file", None):
                    raise ValueError("hosted Oda foreground reads have no file outputs")
                if request["operation"] == "orders" and request["action"] == "change_handoff":
                    from hosted_oda_cart import require_no_pending_write

                    require_no_pending_write(state)
                selection = hosted_oda.tool_request(request)
                directory = receipt_directory(state, create=True)
                return hosted_call(directory, options.request_id, request, plugin, build, selection=selection)
            directory = receipt_directory(state, create=options.action != "store-result")
            import dots_oda_recipes
            from functools import cache

            @cache
            def oda_status():
                return dots_oda_recipes.pair_status(home, state, build)

            def mathem_status():
                import dots_mathem_library
                return dots_mathem_library.discovery(home, build)

            def make_application():
                from runtime_rollback import note_runtime_open

                service_options = service.parser().parse_args(install.service_args(meta)[4:])
                note_runtime_open(state)
                app = service.build_application(service_options, settings)
                if duet:
                    return app
                pair = oda_status()
                if pair["status"] == "verified":
                    app.planning_recipe_source = dots_oda_recipes.RecipeSource(home, state, app.store, build)
                elif pair["status"] == "busy" and app.store.read()["setup"].get("store_choice") in (None, "oda"):
                    app.planning_recipe_source_retry = pair["next"]
                return app

            if options.action in {"store", "store-result"}:
                return duet_store_command(directory, options.request_id, store_input, options.action, make_application, build)

            outputs = {"image_output": options.image_output, "delivery_output": options.delivery_output}
            return call(directory, options.request_id, request, outputs, make_application, build,
                        received_file=getattr(options, "received_delivery_file", None),
                        oda_status=oda_status, mathem_status=mathem_status, duet=duet)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="absolute private installation home")
    parser.add_argument("--host", choices=["dots", "duet"], default="dots", help=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("tools", help="show available operations, installed skill and build")
    source = subparsers.add_parser("oda-recipes-bind", help="link a verified hosted Oda recipe source to this planning home")
    source.add_argument("--hosted-home", required=True, type=Path)
    source.add_argument("--receipt", required=True, type=request_id, help="completed original Oda cart read")
    source.add_argument("--enable-recipes", action="store_true", help="enable Oda recipes when the owner has chosen them")
    command = subparsers.add_parser("call")
    command.add_argument("request_id", type=request_id)
    cli.output_options(command)
    command.add_argument("--received-delivery-file", type=Path,
                         help="verify a PDF retrieved from the requesting conversation before accepting its receipt")
    subparsers.add_parser("receipt").add_argument("request_id", type=request_id)
    subparsers.add_parser("store").add_argument("request_id", type=request_id)
    subparsers.add_parser("store-result").add_argument("request_id", type=request_id)
    subparsers.add_parser("complete-hosted").add_argument("request_id", type=request_id)
    cart = subparsers.add_parser("hosted-cart", help="prepare and apply an approved hosted Oda cart, delivery or checkout operation")
    cart.add_argument("request_id", type=request_id)
    bind = subparsers.add_parser("library-bind", help="pin the owner's private Library file for a scratch Oda cart test")
    bind.add_argument("library_file_id")
    bind.add_argument("--registration", help="reopen the original private file using its enrollment receipt")
    library = subparsers.add_parser("library-cart", help="coordinate a reversible Oda cart test through the pinned Library file")
    library.add_argument("request_id", type=request_id)
    library.add_argument("--input", required=True, type=Path, help="private JSON file containing the cart action")
    shopping_bind = subparsers.add_parser("library-shopping-bind", help="enroll or reopen a private Oda shopping register")
    shopping_bind.add_argument("library_file_id")
    shopping_bind.add_argument("--registration-file", type=Path, help="private file containing the original registration key")
    shopping_bind.add_argument("--checkpoint-file", type=Path, help="JSON library_checkpoint from a previously confirmed version")
    shopping_bind.add_argument("--planning-home", help="exact absolute home of a separate store-free planning installation")
    shopping_bind.add_argument("--transfer-one-product", action="store_true",
                               help="explicitly transfer this eligible one-product register using a separately kept new key file")
    upgrade = subparsers.add_parser("library-shopping-upgrade", help="keep the original settled Oda register on this build")
    upgrade.add_argument("--prepared-program", help="run this exact prepared candidate before selecting it in the original home")
    upgrade.add_argument("library_file_id", nargs="?", help="original private file ID (remembered in the original home)")
    upgrade.add_argument("--registration-file", type=Path, help="original private key file for recovery in new scratch")
    upgrade.add_argument("--checkpoint-file", type=Path, help="last confirmed library_checkpoint for recovery in new scratch")
    shopping = subparsers.add_parser("library-shopping", help="run an ordinary hosted Oda action with its registered Library file")
    shopping.add_argument("request_id", type=request_id)
    shopping.add_argument("--input", required=True, type=Path, help="private JSON file containing the ordinary hosted-cart action")
    native = subparsers.add_parser("native-meny", help="run the pinned MENY native-browser protocol")
    lookup = subparsers.add_parser("meny-library-receipt", help="read a private witnessed native command without opening a merchant")
    lookup.add_argument("library_file_id")
    lookup.add_argument("registration")
    lookup.add_argument("request_id", type=request_id)
    native.add_argument("native_action", choices=installed_dots.ACTIONS)
    native.add_argument("--root", type=Path, help="the separate native MENY root returned by tools")
    mathem = subparsers.add_parser("native-mathem", help="run the attached Mathem app and signed-in Swedish browser")
    mathem.add_argument("native_action", help="action reported by tools.native_mathem")
    options = parser.parse_args()
    try:
        value, code = execute(options)
    except OwnershipLockTimeout:
        value = {"ok": False, "status": "household_busy", "request_id": options.request_id,
                 "error": "Another command still owns this household.",
                 "next": f"Wait for that command to finish, then run receipt {options.request_id} on this home. "
                         "If absent, retry the same UUID and input. Reconcile any incomplete receipt first."}
        code = 1
    except (SystemExit, OSError, RuntimeError, ValueError, argparse.ArgumentTypeError, KeyError, TypeError, AttributeError) as exc:
        if options.action == "native-meny" and options.native_action == "receipt":
            value = {"kind": "core_result", "ok": False, "status": "unavailable",
                     "error": "The original planning installation or ready MENY program pin could not be verified."}
        elif isinstance(exc, (KeyError, TypeError, AttributeError)):
            raise
        elif isinstance(exc, SystemExit):
            value = {"ok": False, "error": "installed household could not start; run install.sh doctor with the original home"}
        else:
            value = {"ok": False, "error": str(exc)}
        code = 1
    if value is not None:
        print(json.dumps(value, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

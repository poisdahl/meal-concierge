"""Report what the planning household knows about its separately connected store."""


ODA_RECIPE_BIND = "oda-recipes-bind --hosted-home PATH --receipt CART_READ_UUID"
ODA_PAIR_BUSY = (
    "Another command is using the hosted Oda home. After it finishes, rerun planning tools or call setup show "
    "with a new request UUID to check the same home and pairing."
)
ODA_PAIR_PENDING = (
    "Pairing with this planning household is pending. A cart read directly in the attached app confirms app access only. "
    "Reopen the known hosted Oda home or follow tools.oda_setup for first enrollment. Use its installed cart get "
    "receipt. If needed, issue cart get there, call the attached get_cart and finish complete-hosted with that "
    "request UUID. In the planning home run "
    + ODA_RECIPE_BIND + ". Add --enable-recipes when the owner has chosen Oda recipes."
)
ODA_RECIPE_SEARCH = (
    "In the linked hosted home call catalog recipes with a query, run the attached recipe_search and finish "
    "complete-hosted. Pass its request UUID and complete result to planning recipes oda_candidates as receipt "
    "and catalog, then call recipes detail with each selected discovery_ref."
)

ODA_RECIPE_OFF = ("Oda recipes are off. If requested, enable them in the planning home with setup apply, "
                  "keep_current=false and changes.recipe_sources.oda=true. " + ODA_RECIPE_SEARCH)
ODA_LIBRARY_WITHOUT_MENU = (
    "This published register has no saved-menu source. Use its installed commands for existing receipts, "
    "delivery, checkout or eligible order changes. "
    "For a saved-menu operation, reopen its original planning-bound shopping journal if one exists. "
    "If no such journal exists, the owner may authorize retiring the settled register and enrolling a new "
    "one with --planning-home. Preserve the original receipts and key. Rebinding this file cannot add a planning home."
)
ODA_FIRST_SHOPPING_SETUP = (
    "For an ordinary shopping request, reuse the verified account, cart and its original workspace or Library "
    "journal. If this is known first enrollment for that cart, create the owner-only shopping file and retain "
    "its recovery key separately in the household's approved private storage as part of setup. No separate "
    "file-creation or routine cart-use question is needed. Reuse the owner's existing designation of the cart "
    "for exclusive use during this operation. If custody is unknown at first enrollment, ask once whether "
    "anyone else will use the cart. A fresh scratch directory cannot establish first "
    "use or exclusive custody. If an existing journal, another shopper or the private recovery destination "
    "is in doubt, resolve that specific issue before making changes. For saved-menu shopping, include "
    "--planning-home /absolute/original/planning/home on the first library-shopping-bind."
)

ODA_LIBRARY_PENDING = (
    "For an unconfirmed first bind, check the original Library file's revision, its local registration "
    "and ownership marker, and any saved checkpoint. If the file is still the original version-zero seed "
    "and there is no evidence of a later publication, resume library-shopping-bind FILE_ID in the original "
    "hosted home with its pending local registration. Include --planning-home only if originally selected. "
    "Keep shopping paused on that same target if the original records are unavailable or conflict."
)
ODA_LIBRARY_RECOVERY = ODA_LIBRARY_PENDING + (
    " For a confirmed published v2 shopping file, use a clean hosted Oda home on writable scratch with "
    "the build that last enrolled or upgraded this file and the same attached Oda connection. Run library-shopping-bind FILE_ID "
    "--registration-file PRIVATE_KEY_FILE and include --checkpoint-file CHECKPOINT_JSON when saved. "
    "Use private file paths and keep key contents out of chat. If the original key is missing, pause shopping "
    "until its private copy is recovered. Read any pending operation by its original UUID. To recover a "
    "settled file directly on a newer build, run library-shopping-upgrade FILE_ID --registration-file "
    "PRIVATE_KEY_FILE --checkpoint-file CHECKPOINT_JSON using the latest confirmed checkpoint. If its enrolled "
    "planning home was also lost, first bind on the last active build, restore the private planning backup "
    "and use restore_planning there. Then update the recovered homes in place."
)
ODA_LIBRARY_UPGRADE = (
    "Reopen the original Oda shopping register on the new build with library-shopping-upgrade. For an "
    "in-place update, use the upgrade command returned by prepare-program, then apply that prepared program. "
    "A pending operation needs its original build until settled. Keep the original key and receipts."
)


def preference_question(current, schedule):
    choice = current["store_choice"]
    names = {"oda": "Oda", "meny": "MENY", "mathem": "Mathem", "none": "to continue without a store"}
    people, portions = current["people"], current["portions"]
    household = (f"This household plans for {people} {'person' if people == 1 else 'people'}, "
                 f"with {portions} {'portion' if portions == 1 else 'portions'} per dish.")
    enabled = schedule.get("enabled")
    weekly = f" The saved weekly planning schedule is {'on' if enabled else 'off'}." if isinstance(enabled, bool) else ""
    if people != portions:
        household += " You can set dinner servings to match the household size."
    return f"You chose {names[choice]}. {household}{weekly} Keep these settings or change them?"


def mathem_readiness(registration):
    library = registration.get("library_status")
    workspace = registration.get("workspace_status")
    command = registration.get("call_command")
    if registration.get("enrolled") and command in {"call", "library-call"}:
        route = f"native-mathem {command}"
        next_action = ("For task-local storage, use native-mathem library-bind before the first Mathem command. "
                       "On retained storage, use " if command == "call" else "Use ")
        next_action += f'{route} with a new request ID and {{"operation":"status"}} to check the attached Mathem app.'
        return {
            "connection_check": {
                "status": "historical_enrollment",
                "scope": "Local registration records a previous Mathem app and signed-in browser enrollment.",
                "next_action": next_action,
            },
            "shopping_storage": {"status": "private_library_bound" if library else "workspace_registered",
                                 "command": route,
                                 "scope": "Use the enrolled Mathem household for its current preferences, saved menus and shopping."},
        }
    if library == "original_build_required":
        storage, next_action = "original_build_required", "Open the original build for this Mathem Library registration."
    elif library == "restore_original_registration":
        storage, next_action = "requires_recovery", registration["next_action"]
    elif library:
        storage = "requires_recovery"
        next_action = ("Finish the interrupted native-mathem library-bind in this planning home on its original "
                       "build with the same private Library file ID. Include the saved checkpoint if available.")
    elif workspace == "finish_enrollment":
        storage = "enrollment_incomplete"
        next_action = "Finish native-mathem init in the original planning home using its saved settings."
    elif workspace == "unavailable":
        storage = "unavailable"
        next_action = "Check the original Mathem workspace and registration after any active command finishes."
    else:
        storage = "no_local_registration"
        next_action = ("Reopen any existing Mathem workspace or private Library registration. "
                       "For first enrollment, follow tools.native_mathem in this planning home.")
    return {"connection_check": {"status": "unverified", "next_action": next_action},
            "shopping_storage": {"status": storage}}


def store_readiness(setup, oda_status, mathem_status=None, *, oda_recipes_enabled):
    choice = setup.get("store_choice")
    result = {
        "provider": "none",
        "selected_store": choice,
        "household_preferences": setup["status"],
        "local_recipes_available": True,
        "shopping_lists_available": True,
        "connection_check": {"status": "not_checked"},
        "shopping_storage": {"status": "not_checked"},
        "checkout_check": {"status": "not_checked"},
        "cross_task_reopen": "not_checked",
    }
    if choice is None or choice == "none":
        result["connection_check"]["status"] = "no_store_selected" if choice is None else "skipped"
        return result
    if choice == "mathem" and mathem_status:
        result.update(mathem_readiness(mathem_status()))
        return result
    if choice != "oda":
        result["connection_check"]["next_action"] = f"Verify the selected {choice} household with tools.native_{choice}."
        return result

    pair = oda_status() if oda_status else {"status": "unpaired"}
    if pair["status"] == "busy":
        result["connection_check"] = {"status": "busy", "pairing": "busy", "next_action": ODA_PAIR_BUSY}
        result["recipe_source"] = {"status": "busy", "next_action": ODA_PAIR_BUSY}
        return result
    if pair["status"] != "verified":
        result["connection_check"] = {
            "status": "unverified",
            "pairing": pair["status"],
            "next_action": ("Keep the saved planning pairing. Recheck the original hosted home and its original "
                            "cart-read receipt on matching builds after any active command finishes. If the records "
                            "are confirmed missing, restore them from the original private backup if available. "
                            "Use a fresh installed cart read to check current app access." if pair["status"] == "unavailable"
                            else ODA_PAIR_PENDING),
        }
        if pair["status"] == "unavailable":
            result["recipe_source"] = {"status": "requires_recovery"}
            result["shopping_storage"]["next_action"] = (
                "Shopping storage could not be checked from this planning home. If the original shopping journal "
                "is already open, continue eligible operations through its discovered commands. Workspace shopping "
                "needs the original hosted workspace. Use existing_library_recovery only when an ordinary private "
                "Library register needs recovery."
            )
            result["shopping_storage"]["existing_library_recovery"] = ODA_LIBRARY_RECOVERY
        else:
            result["recipe_source"] = {"status": "pairing_pending",
                                       "next_action": "After binding with Oda recipes enabled, use this workflow. " + ODA_RECIPE_SEARCH}
        return result
    result["connection_check"] = {
        "status": "historical_read_verified", "pairing": pair["status"],
        "request_id": pair["request_id"], "observed_at": pair["observed_at"],
        "scope": "Original installed Oda cart read reported by ChatGPT. Run a fresh read to check current access.",
        "next_action": "Reuse the hosted_home and plugin_id from tools.oda_recipe_source for this household.",
    }
    result["recipe_source"] = {"status": "enabled" if oda_recipes_enabled else "disabled",
                               "next_action": ODA_RECIPE_SEARCH if oda_recipes_enabled else ODA_RECIPE_OFF}
    shopping = pair.get("shopping", {})
    command = shopping.get("cart_write_command")
    if command in ("hosted-cart", "library-shopping"):
        storage = {"status": "workspace_journal_supported" if command == "hosted-cart" else "private_library_bound",
                   "scope": "Installed shopping route. Reopen its original journal before continuing an operation."}
        if command == "library-shopping":
            storage["planning_source_bound"] = shopping.get("planning_source_bound") is True
            if shopping.get("planning_source_bound") is False:
                storage["next_action"] = ODA_LIBRARY_WITHOUT_MENU
        result["shopping_storage"] = storage
        if shopping.get("checkout_vipps_start") == "begin_vipps_checkout":
            result["checkout_check"].update(command=command, vipps_start="begin_vipps_checkout")
    elif shopping.get("library_shopping_upgrade") == "library-shopping-upgrade":
        result["shopping_storage"] = {"status": "requires_upgrade", "command": "library-shopping-upgrade",
                                      "next_action": ODA_LIBRARY_UPGRADE}
    elif shopping.get("library_shopping_recovery") == "library-shopping-bind":
        result["shopping_storage"] = {"status": "requires_recovery", "command": "library-shopping-bind",
                                      "next_action": ODA_LIBRARY_RECOVERY}
    elif shopping.get("library_shopping_setup") == "library-shopping-bind":
        storage = {"status": "requires_registration", "command": "library-shopping-bind"}
        if shopping.get("library_shopping_interrupted"):
            storage["next_action"] = (ODA_LIBRARY_PENDING + " If already published, rerun the same bind with "
                                      "the original local registration to authenticate the current revision.")
        else:
            storage["next_action"] = ODA_FIRST_SHOPPING_SETUP
            storage["existing_library_recovery"] = ODA_LIBRARY_RECOVERY
        result["shopping_storage"] = storage
    elif shopping.get("library_shopping_retired") is True:
        result["shopping_storage"] = {"status": "retired",
                                      "next_action": "Use library-shopping on the original published build with the "
                                                     "original operation UUID and action=status for historical receipt lookup."}
    elif shopping.get("cart_write_unavailable"):
        result["shopping_storage"] = {"status": "unavailable", "reason": shopping["cart_write_unavailable"]}
    return result

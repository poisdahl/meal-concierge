"""Report what the planning household knows about its separately connected store."""


def preference_question(current, schedule):
    choice = current["store_choice"]
    names = {"oda": "Oda", "meny": "MENY", "mathem": "Mathem", "none": "to continue without a store"}
    people, portions = current["people"], current["portions"]
    household = (f"This household plans for {people} {'person' if people == 1 else 'people'}, "
                 f"with {portions} {'portion' if portions == 1 else 'portions'} per dish.")
    enabled = schedule.get("enabled")
    weekly = f" The saved weekly planning schedule is {'on' if enabled else 'off'}." if isinstance(enabled, bool) else ""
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


def store_readiness(setup, oda_status, mathem_status=None):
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
    if pair["status"] != "verified":
        result["connection_check"] = {
            "status": "unverified",
            "pairing": pair["status"],
            "next_action": ("Restore the original linked hosted Oda home and receipt." if pair["status"] == "unavailable"
                            else "Use a successful installed hosted Oda cart read to link its home with oda-recipes-bind."),
        }
        return result
    result["connection_check"] = {
        "status": "historical_read_verified", "request_id": pair["request_id"], "observed_at": pair["observed_at"],
        "scope": "Original installed Oda cart read reported by ChatGPT. Run a fresh read to check current access.",
    }
    shopping = pair.get("shopping", {})
    command = shopping.get("cart_write_command")
    if command in ("hosted-cart", "library-shopping"):
        storage = {"status": "workspace_journal_supported" if command == "hosted-cart" else "private_library_bound",
                   "scope": "Installed shopping route. Reopen its original journal before continuing an operation."}
        if command == "library-shopping":
            storage["planning_source_bound"] = shopping.get("planning_source_bound") is True
        result["shopping_storage"] = storage
        if shopping.get("checkout_vipps_start") == "begin_vipps_checkout":
            result["checkout_check"].update(command=command, vipps_start="begin_vipps_checkout")
    elif shopping.get("library_shopping_setup") == "library-shopping-bind":
        result["shopping_storage"] = {"status": "requires_registration", "command": "library-shopping-bind"}
    elif shopping.get("library_shopping_retired") is True:
        result["shopping_storage"] = {"status": "retired"}
    elif shopping.get("cart_write_unavailable"):
        result["shopping_storage"] = {"status": "unavailable", "reason": shopping["cart_write_unavailable"]}
    return result

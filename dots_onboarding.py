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


def store_readiness(setup, oda_status):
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

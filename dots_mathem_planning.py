"""Seed the first Mathem household from the selected Dot's planning installation."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

import install
from core import first_store_state, initial_state
from on_demand import MAX_HOUSEHOLD_STATE, _private_directory, _sync_directory


def seed_planning_state(home, destination_state, settings):
    """Caller owns home/.installer.lock and publishes the new directory only after success."""
    from foreground import original_path
    from recipes import RecipeStore

    home, destination = Path(home), Path(destination_state)
    meta = install.completed_manifest(home)
    source = Path(meta["paths"]["state"])
    source_config = Path(meta["paths"]["config"])
    if (meta.get("home") != str(home) or meta.get("manager") != "external"
            or source.resolve(strict=True) != source or not source.is_relative_to(home)
            or source_config.resolve(strict=True) != source_config or not source_config.is_relative_to(home)):
        raise ValueError("use the original private Dot planning installation for Mathem")
    original_path(source_config)
    _private_directory(source)
    original_path(source / "state.json")
    original_path(source / "recipes.sqlite3")
    config = install.bounded_json(source_config)
    if config.get("provider") != "none" or settings.get("provider") != "mathem" or settings["household"] != config.get("household"):
        raise ValueError("use the original planning household name when connecting Mathem")
    destination.mkdir(mode=0o700, exist_ok=True)
    _private_directory(destination)
    if any(destination.iterdir()):
        raise ValueError("Mathem planning can only be seeded into a new empty staging directory")
    with install.data_ownership(meta):
        stored = install.bounded_json(source / "state.json", MAX_HOUSEHOLD_STATE)
        if stored.get("household") != settings["household"]:
            raise ValueError("the source planning household changed")
        planning = first_store_state(stored, "mathem")
        # New store and payment state use the Swedish defaults. Historical sends,
        # external credentials and task-specific file receipts belong to the source.
        state = initial_state(settings)
        for field in ("profile", "menu", "shopping_list", "menu_ingredient_decisions", "menu_planning",
                      "recipe_usage", "recipe_usage_requests", "planning_feedback", "batch_outcomes"):
            if field in planning:
                state[field] = planning[field]
        db = destination / "recipes.sqlite3"
        with closing(sqlite3.connect((source / db.name).as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(db)) as copied:
                original.backup(copied)
        os.chmod(db, 0o600)
        RecipeStore(db, settings["household"]).search(limit=1)
        assets = source / "recipe-assets"
        if os.path.lexists(assets):
            install.copy_data(assets, destination / assets.name)
        install.write_json(destination / "state.json", state)
        _sync_directory(destination)

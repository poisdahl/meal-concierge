"""Replace a closed, idle Mathem tab while retaining the original household."""
import os

from clients import dots, dots_session
from core import HouseholdError
import on_demand
from runtime_ownership import file_lock


HISTORY = "dots_mathem_replacement_tabs"


def tab_id(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 200 or value != value.strip() or not value.isprintable():
        raise ValueError("use a bounded Mathem cloud browser tab ID")
    return value


def tabs(config, state):
    history = state.get(HISTORY, [])
    if not isinstance(history, list):
        raise HouseholdError("restore the original Mathem tab history")
    result = [config["browser_binding"]["tab_id"], *(tab_id(entry) for entry in history)]
    if len(set(result)) != len(result):
        raise HouseholdError("restore the original Mathem tab history")
    return result


def lock_active(stack, config, state, registry, owner, *, from_library=False):
    active = tabs(config, state)[-1]
    if active != config["browser_binding"]["tab_id"]:
        target = dots_session.tab_target(config["browser_binding"], active)
        stack.enter_context(file_lock(registry / (target + ".lock")))
        path = registry / (target + ".json")
        # Another authenticated Library task may have replaced the tab since
        # this scratch computer last opened the same current journal.
        if os.path.lexists(path):
            if on_demand._read_file(path, dots_session.MAX_LINE) != dots.encoded(owner):
                raise HouseholdError("restore the original Mathem tab ownership")
        elif from_library:
            dots_session.publish_native_record(path, owner)
        else:
            raise HouseholdError("restore the original Mathem tab ownership")
    return dots_session.with_tab(config, active)


def can_replace(state):
    from dots_mathem import frame_live

    return not frame_live(state.get("dots_mathem_live_write")) and not any(state.get(key) for key in (
            "pending_checkout", "pending_cart_change", "managed_product_apply_fence", "dots_mathem_delivery",
            "pending_cancellation", "order_change"))


def handle(request, config, store, provider, registry, owner):
    from dots_mathem import verify_enrollment

    original = store.read()
    seen = tabs(config, original)
    if request["action"] == "status":
        dots.object_fields(request, {"operation", "action"}, {"operation", "action"})
        return {"status": "bound", "tab_id": seen[-1], "can_replace": can_replace(original)}
    fields = {"operation", "action", "previous_tab_id", "tab_id"}
    dots.object_fields(request, fields, fields)
    previous, replacement = tab_id(request["previous_tab_id"]), tab_id(request["tab_id"])
    if previous != seen[-1] or replacement in seen:
        raise HouseholdError("replace the current Mathem tab with a new tab in the same cloud browser")
    if not can_replace(original):
        raise HouseholdError("reconcile the original Mathem operation before replacing its tab")
    target = dots_session.tab_target(config["browser_binding"], replacement)
    path = registry / (target + ".json")
    with file_lock(registry / (target + ".lock")):
        if os.path.lexists(path) and on_demand._read_file(path, dots_session.MAX_LINE) != dots.encoded(owner):
            raise HouseholdError("the replacement Mathem tab already belongs to another household")
        provider.config = dots_session.with_tab(config, replacement)
        verify_enrollment(provider)
        with store.locked() as state:
            if (not can_replace(state) or tabs(config, state) != seen
                    or state["dots_mathem_binding"] != original["dots_mathem_binding"]):
                raise HouseholdError("the original Mathem browser configuration changed")
            dots_session.publish_native_record(path, owner)
            state[HISTORY] = [*seen[1:], replacement]
    return {"status": "browser_rebound", "tab_id": replacement, "previous_tab_id": previous}

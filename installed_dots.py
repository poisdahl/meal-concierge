"""Launch the native MENY household with its originally selected installed release."""
from contextlib import ExitStack
import os
from pathlib import Path
import re
import subprocess

import install
from runtime_ownership import file_lock


PIN = "native-meny-program.json"
BOUND_PIN = "native-meny-connected-program.json"
ACTIONS = ("init", "call", "receipt", "inspect-cart", "observe", "reset-legacy-cart", "rebind-tab", "use-current",
           "recover-expired-checkout", "recover-checkout-tab", "library-bind", "library-call", "library-inspect",
           "library-finish", "library-reconcile", "library-use-current")


def pinned_release(home, code_root, pin_name=PIN):
    root = home / ("native-meny" if pin_name == PIN else "native-meny-connected")
    pin = install.bounded_json(home / pin_name)
    if (not isinstance(pin, dict) or set(pin) != {"format", "root", "release", "build", "phase"}
            or type(pin["format"]) is not int or pin["format"] not in (1, 2)
            or pin["phase"] not in ("initializing", "ready") or pin["root"] != str(root) or not isinstance(pin["build"], dict)
            or not isinstance(pin["release"], str) or not re.fullmatch(r"release-[a-f0-9]{32}", pin["release"])):
        raise ValueError("the original native MENY program pin changed")
    release = code_root / pin["release"]
    if release.is_symlink() or not release.is_dir():
        raise ValueError("restore the original pinned MENY program")
    return release, pin


def verified_pin(home, code_root, current, build, pin_name=PIN):
    release, pin = pinned_release(home, code_root, pin_name)
    identity = build if release == current else install.candidate_identity(release)
    if identity != pin["build"]:
        raise ValueError("the pinned native MENY executable changed; restore its verified release")
    return release, pin


def discovery(home, meta, current, build):
    result = describe(home, meta, current, build, PIN)
    if os.path.lexists(home / BOUND_PIN):
        result["bound_household"] = describe(home, meta, current, build, BOUND_PIN)
    elif result["status"] == "pinned":
        try:
            if original_unbound(home):
                result["bound_household"] = describe(home, meta, current, build, BOUND_PIN)
        except (OSError, ValueError, RuntimeError):
            pass  # Discovery can still report the program pin when original state is unavailable.
    return result


def describe(home, meta, current, build, pin_name):
    release = current
    root = home / ("native-meny" if pin_name == PIN else "native-meny-connected")
    result = {"command": "native-meny", "root": str(root), "actions": list(ACTIONS)}
    if os.path.lexists(home / pin_name):
        try:
            release, pin = verified_pin(home, Path(meta["code_root"]), current, build, pin_name)
        except (OSError, ValueError, RuntimeError) as exc:
            return {**result, "status": "pin_unavailable", "error": str(exc)}
        result.update(status="pinned" if pin["phase"] == "ready" else "initializing",
                      build=pin["build"], current_program=release == current)
    else:
        result["status"] = "uninitialized"
    if not (release / "clients/dots_meny_library.py").is_file():
        result["actions"] = [action for action in ACTIONS if not action.startswith("library-")]
    elif not (current / "clients/dots_meny_upgrade.py").is_file() or not os.path.lexists(root / "native-meny-library.json"):
        result["actions"].remove("library-use-current")
    if (release / "clients/dots_meny_cancellation.py").is_file():
        result["order_cancellation_actions"] = ["cancel_prepare", "cancel_confirm", "cancel_reconcile"]
    return {**result, "guide": str(release / "docs/dots.md")}


def native_root_lock(root):
    from clients import dots
    import on_demand

    dots.existing_root(root)
    on_demand._read_file(root / "command.lock", 0)
    return file_lock(root / "command.lock")


def verify_native_root(root):
    from clients import dots, dots_session as native
    import on_demand

    dots.existing_root(root / "calls")
    data = on_demand._read_file(root / "config.json", native.MAX_LINE)
    config = native.configuration(on_demand._json(data))
    _, state, active = native.load_bound_state(root, data, config)
    if state.get("version") != native.STATE_VERSION:
        raise ValueError("the installed MENY program cannot verify this native household state version")
    with ExitStack() as stack:
        native.native_ownership(stack, root, config, new=False,
                                active_tab=active["browser_binding"]["tab_id"] if active != config else None)
    return state


def original_unbound(home):
    from clients import dots_session as native
    import on_demand

    root = home / "native-meny"
    with native_root_lock(root):
        config = native.configuration(on_demand._json(on_demand._read_file(root / "config.json", native.MAX_LINE)))
        if config.get("browser_binding") is not None:
            return False
        verify_native_root(root)
        return True


def switch_program(root, pin_path, pin):
    from clients.dots_session import native_household_idle

    with native_root_lock(root):
        if os.path.lexists(root / "native-meny-library.json"):
            raise ValueError("keep the issuing native MENY build with its private Library journal")
        state = verify_native_root(root)
        if not native_household_idle(state):
            raise ValueError("resolve the original native MENY operation before switching its installed program")
        install.write_json(pin_path, pin)


def launch(home, meta, current, build, action, root):
    root = Path(root) if root is not None else home / "native-meny"
    code = Path(meta["code_root"])
    if root == home / "native-meny":
        pin_name = PIN
    elif root == home / "native-meny-connected":
        pin_name = BOUND_PIN
        if action != "receipt" and not os.path.lexists(home / pin_name):
            _, original = verified_pin(home, code, current, build)
            if original["phase"] != "ready" or not original_unbound(home):
                raise ValueError("the connected sibling requires the original unbound native MENY household")
    else:
        raise ValueError("use the native MENY root discovered for this planning home")
    pin_path = home / pin_name
    selected = {"format": 2, "root": str(root), "release": current.name, "build": build, "phase": "ready"}
    if not os.path.lexists(pin_path):
        if action != "init" or os.path.lexists(root):
            raise ValueError("use init for a new native MENY root; existing standalone roots keep their original runner")
        install.write_json(pin_path, {**selected, "phase": "initializing"})
    release, pin = verified_pin(home, code, current, build, pin_name)
    selected["format"] = pin["format"]
    if action == "receipt" and pin["phase"] != "ready":
        raise ValueError("receipt lookup requires the original ready native MENY program pin")
    if (pin["phase"] == "initializing" and os.path.lexists(root)
            and not (action == "init" and pin["format"] == 2)):
        from clients import dots, dots_session as native
        import on_demand

        with native_root_lock(root):
            verify_native_root(root)
            if pin["format"] == 2:
                data = on_demand._read_file(root / "config.json", native.MAX_LINE)
                expected = {"root": str(root), "config_sha256": dots.digest(data)}
                if on_demand._read_file(native.installed_intent_path(root), native.MAX_LINE) != dots.encoded(expected):
                    raise ValueError("the original installed MENY initialization intent changed")
            pin = {**pin, "phase": "ready"}
            install.write_json(pin_path, pin)
    if pin["phase"] == "ready" and action == "init":
        raise ValueError("the original MENY household is already registered; restore it if its files are missing")
    if pin["phase"] == "initializing" and action != "init":
        raise ValueError("finish the original MENY initialization before using this household")
    if action == "library-use-current":
        from clients.dots_meny_upgrade import protocol
        return protocol(root, pin_path, pin, selected)
    if action == "use-current":
        if pin != selected:
            switch_program(root, pin_path, selected)
        else:
            with native_root_lock(root):
                verify_native_root(root)
        return {"ok": True, "status": "native_program_selected", "root": str(root), "build": build}, 0
    # Forward the existing bidirectional host protocol and let the child own stdout.
    child_action = "init-installed" if action == "init" and pin["format"] == 2 else action
    if action in {"receipt", "recover-expired-checkout", "recover-checkout-tab"}:
        # Inspection and recovery use current while leaving the original program pin intact.
        release = current
    result = subprocess.run([release / "venv/bin/python", "-I", "-B", release / "clients/dots_session.py",
                             child_action, "--root", root])
    if action == "init" and result.returncode == 0:
        install.write_json(pin_path, {**pin, "phase": "ready"})
    return None, result.returncode

"""Launch the native MENY household with its originally selected installed release."""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess

import install
from runtime_ownership import file_lock


PIN = "native-meny-program.json"
ACTIONS = ("init", "call", "inspect-cart", "observe", "reset-legacy-cart", "rebind-tab", "use-current")


def pinned_release(home, code_root):
    pin = install.bounded_json(home / PIN)
    if (not isinstance(pin, dict) or set(pin) != {"format", "root", "release", "build", "phase"}
            or type(pin["format"]) is not int or pin["format"] != 1 or pin["phase"] not in ("initializing", "ready")
            or pin["root"] != str(home / "native-meny") or not isinstance(pin["build"], dict)
            or not isinstance(pin["release"], str) or not re.fullmatch(r"release-[a-f0-9]{32}", pin["release"])):
        raise ValueError("the original native MENY program pin changed")
    release = code_root / pin["release"]
    if release.is_symlink() or not release.is_dir():
        raise ValueError("restore the original pinned MENY program")
    return release, pin


def verified_pin(home, code_root, current, build):
    release, pin = pinned_release(home, code_root)
    identity = build if release == current else install.candidate_identity(release)
    if identity != pin["build"]:
        raise ValueError("the pinned native MENY executable changed; restore its verified release")
    return release, pin


def discovery(home, meta, current, build):
    release = current
    result = {"command": "native-meny", "root": str(home / "native-meny"), "actions": list(ACTIONS)}
    if os.path.lexists(home / PIN):
        try:
            release, pin = verified_pin(home, Path(meta["code_root"]), current, build)
        except (OSError, ValueError, RuntimeError) as exc:
            return {**result, "status": "pin_unavailable", "error": str(exc)}
        result.update(status="pinned" if pin["phase"] == "ready" else "initializing",
                      build=pin["build"], current_program=release == current)
    else:
        result["status"] = "uninitialized"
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
    _, state, _ = native.load_bound_state(root, data, native.configuration(on_demand._json(data)))
    if state.get("version") != native.STATE_VERSION:
        raise ValueError("the installed MENY program cannot verify this native household state version")
    return state


def switch_program(root, home, pin):
    from clients import dots, dots_meny_checkout as checkout, dots_meny_delivery as delivery, dots_meny_edit as edit

    with native_root_lock(root):
        state = verify_native_root(root)
        delivery_record = state.get(delivery.STATE_KEY) or {}
        purchase = state.get(checkout.STATE_KEY) or {}
        now = datetime.now(timezone.utc)
        live_review = any(record.get("status") == status and dots.timestamp(record["expires_at"]) > now
                          for record, status in ((delivery_record, "delivery_review"), (purchase, "checkout_review")))
        if (any(state.get(key) for key in delivery.ORDINARY)
                or state.get("managed_product_apply_fence") or edit.active(state) or live_review
                or delivery_record.get("status") in delivery.PENDING or purchase.get("status") == "checkout_pending"):
            raise ValueError("resolve the original native MENY operation before switching its installed program")
        install.write_json(home / PIN, pin)


def launch(home, meta, current, build, action, root):
    root = Path(root) if root is not None else home / "native-meny"
    if root != home / "native-meny":
        raise ValueError("use the native MENY root discovered for this planning home")
    code = Path(meta["code_root"])
    selected = {"format": 1, "root": str(root), "release": current.name, "build": build, "phase": "ready"}
    if not os.path.lexists(home / PIN):
        if action != "init" or os.path.lexists(root):
            raise ValueError("use init for a new native MENY root; existing standalone roots keep their original runner")
        install.write_json(home / PIN, {**selected, "phase": "initializing"})
    release, pin = verified_pin(home, code, current, build)
    if pin["phase"] == "initializing" and os.path.lexists(root):
        # The native init may have finished immediately before the launcher stopped.
        with native_root_lock(root):
            verify_native_root(root)
            pin = {**pin, "phase": "ready"}
            install.write_json(home / PIN, pin)
    if pin["phase"] == "ready" and action == "init":
        raise ValueError("the original MENY household is already registered; restore it if its files are missing")
    if pin["phase"] == "initializing" and action != "init":
        raise ValueError("finish the original MENY initialization before using this household")
    if action == "use-current":
        if pin != selected:
            switch_program(root, home, selected)
        else:
            with native_root_lock(root):
                verify_native_root(root)
        return {"ok": True, "status": "native_program_selected", "root": str(root), "build": build}, 0
    # Forward the existing bidirectional host protocol and let the child own stdout.
    result = subprocess.run([release / "venv/bin/python", "-I", "-B", release / "clients/dots_session.py",
                             action, "--root", root])
    if action == "init" and result.returncode == 0:
        install.write_json(home / PIN, {**pin, "phase": "ready"})
    return None, result.returncode

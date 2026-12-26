#!/usr/bin/env python3
"""Run an installed Meal Concierge household on Claude Duet's cloud computer."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import uuid
from zipfile import BadZipFile

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE))

from build_identity import read as read_build
import cli
import duet_checkpoints as checkpoints
from duet_checkpoints import CheckpointError
import foreground
import install
from runtime_ownership import OwnershipLockTimeout, file_lock


def separate(first, second):
    return not (first.is_relative_to(second) or second.is_relative_to(first))


def canonical(path):
    path = path.expanduser()
    if path.is_symlink():
        raise CheckpointError("Use the original project or scratch directory, without a symlink.")
    return path.resolve()


def exact_source():
    def git(*arguments):
        result = subprocess.run(["git", "-C", str(SOURCE), *arguments], check=True,
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip()

    try:
        commit = git("rev-parse", "HEAD")
        if (Path(git("rev-parse", "--show-toplevel")).resolve() != SOURCE
                or git("status", "--porcelain", "--untracked-files=all")
                or not checkpoints.COMMIT.fullmatch(commit)):
            raise CheckpointError("Use a clean checkout of the exact Meal Concierge commit.")
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckpointError("Use a clean Git checkout of the exact Meal Concierge commit.") from exc
    return commit


class Household:
    def __init__(self, options):
        self.project = canonical(options.project)
        self.root = canonical(options.scratch)
        self.home = self.root / "home"
        self.program = self.root / "program"
        self.binding = self.root / "duet-session.json"
        self.payload = self.root / "checkpoint.zip"
        self.expected = options.expect
        if (not separate(self.root, self.project) or not separate(self.root, SOURCE)
                or not separate(self.project, SOURCE)
                or self.root.is_relative_to(Path("/mnt/project-files"))):
            raise CheckpointError("Use separate paths for the source, task-local scratch and the private project.")

    def lock(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CheckpointError("Use an owner-only directory on the task's local disk.")
        return file_lock(self.root / "duet.lock", wait_seconds=15)

    def session(self):
        if not self.binding.exists():
            raise CheckpointError("Open the household with resume in a clean task-local scratch directory.")
        value = checkpoints.read_json(self.binding)
        if value.get("project") != str(self.project):
            raise CheckpointError("This scratch directory belongs to another project.")
        return value

    def history(self):
        if not self.project.is_dir() or self.project.is_symlink():
            raise CheckpointError("Open the existing private Duet project folder.")
        return checkpoints.history(self.project)

    def head(self):
        records = self.history()
        digest = checkpoints.latest(records, self.expected)
        if digest is None:
            raise CheckpointError("This project has no published household. Use init only for a new household.")
        record = records[digest]
        checkpoints.verify_archive(self.project, record)
        return digest, record

    def install(self, action, *args, uv=None):
        with (self.root / "installer.log").open("ab") as log:
            result = subprocess.run([sys.executable, "-I", "-B", str(SOURCE / "install.py"),
                                     action, "--home", str(self.home), *map(str, args),
                                     *(["--uv", uv] if uv else [])],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        if result.returncode:
            raise CheckpointError(f"Installer {action} did not complete. Check the private installer.log in the task scratch.")

    def runtime(self):
        meta = install.completed_manifest(self.home)
        release = Path(meta["release"])
        if (meta["manager"] != "external" or Path(meta["code_root"]) != self.program
                or Path(meta["paths"]["state"]) != self.home / "state"
                or Path(meta["paths"]["config"]) != self.home / "config.json"
                or (self.program / "current").resolve() != release
                or checkpoints.read_json(self.home / "config.json").get("provider") != "none"):
            raise CheckpointError("Use the original Duet planning installation.")
        build = read_build(release)
        installed = meta.get("runtime_identity")
        if (not build.get("source_commit") or build.get("source_modified") is not False
                or build.get("identity_status") != "recorded" or not installed
                or any(build.get(key) != value for key, value in installed.items())):
            raise CheckpointError("The Duet household needs its original verified program build.")
        return meta, release, {key: build[key] for key in ("source_commit", "source_sha256", "release_tag")}

    def foreground(self, action, *arguments, request=None):
        _meta, release, _build = self.runtime()
        completed = subprocess.run([str(release / "venv/bin/python"), "-I", "-B", str(release / "foreground.py"),
                                    "--home", str(self.home), "--host", "duet", action, *map(str, arguments)],
                                   input=checkpoints.encode(request) if request is not None else b"",
                                   capture_output=True)
        value = json.loads(completed.stdout)
        if not isinstance(value, dict) or type(value.get("ok")) is not bool:
            raise CheckpointError("The installed tool returned no result. Inspect the original request receipt.")
        return value, completed.returncode

    def bootstrap(self, options):
        if self.home.exists() or self.program.exists() or self.binding.exists():
            raise CheckpointError("Use separate clean scratch for setup, resume or update. Recover pending work in its original scratch.")
        commit = exact_source()
        action = options.action
        base, record = None, None
        install_args = ["--manager", "external", "--provider", "none", "--code-root", self.program]
        if action == "init":
            if self.expected is not None:
                raise CheckpointError("Resume the previously confirmed project instead of initializing it.")
            if self.project.exists():
                if not self.project.is_dir() or any(self.project.iterdir()):
                    raise CheckpointError("This project already has data. Use resume or choose a new private project subdirectory.")
            else:
                self.project.mkdir(mode=0o700)
            if options.backup:
                backup = canonical(options.backup)
                if not separate(self.root, backup) or not separate(self.project, backup):
                    raise CheckpointError("Keep the original backup outside the project and scratch directories.")
                checkpoints.validate_backup(backup)
                self.install("restore", "--backup", backup)
                install_args += ["--adopt", "--legacy-unit", "none"]
            else:
                install_args += ["--household", options.household]
        else:
            base, record = self.head()
            old_commit = record["build"]["source_commit"]
            if action == "resume" and commit != old_commit:
                raise CheckpointError(f"Resume with the checkpoint's exact program commit {old_commit}. Use update for a newer build.")
            if action == "update":
                if self.expected != base:
                    raise CheckpointError("Update needs --expect with the exact current checkpoint.")
                result = subprocess.run(["git", "-C", str(SOURCE), "merge-base", "--is-ancestor", old_commit, commit],
                                        capture_output=True, timeout=10)
                if old_commit == commit or result.returncode:
                    raise CheckpointError("Update from a newer descendant commit with the original build in its Git history.")
            with tempfile.TemporaryDirectory(dir=self.root) as staging:
                backup = Path(staging) / "restored"
                checkpoints.extract(self.project, record, backup)
                self.install("restore", "--backup", backup)
            install_args += ["--adopt", "--legacy-unit", "none"]
        self.install("install", *install_args, uv=options.uv)
        _meta, _release, build = self.runtime()
        if build["source_commit"] != commit or (action == "resume" and
                build["source_sha256"] != record["build"]["source_sha256"]):
            raise CheckpointError("The installed bytes differ from the pinned program.")
        session = {"project": str(self.project), "household_id": record["household_id"] if record else str(uuid.uuid4()),
                   "base": base, "pending": None if action == "resume" else action, "candidate": None}
        health, code = self.foreground("tools")
        if code or health["build"]["source_sha256"] != build["source_sha256"]:
            raise CheckpointError("The installed Duet foreground runner failed its build check.")
        install.write_json(self.binding, session)
        if action == "resume":
            if self.head()[0] != base:
                raise CheckpointError("The project advanced during restore. Open its current checkpoint in clean scratch.")
            return self.result(base, record, status="resumed")
        return self.result(*self.finish(session), status="ready")

    def ready(self):
        session = self.session()
        if session.get("pending"):
            raise CheckpointError("This task has unsealed work. Run recover in its original scratch before another call.")
        digest, record = self.head()
        if session["base"] != digest or session["household_id"] != record["household_id"]:
            raise CheckpointError("The project advanced. Resume its current checkpoint in a clean scratch directory.")
        build = self.runtime()[2]
        if any(build[key] != record["build"][key] for key in ("source_commit", "source_sha256")):
            raise CheckpointError("This task's running build differs from its checkpoint.")
        return session, digest, record

    def begin(self, session, request_id):
        session.update(pending=request_id, candidate=None)
        install.write_json(self.binding, session)

    def check_publication(self, session, record, digest):
        """A stale recover must not knowingly fork an otherwise usable history."""
        records = self.history()
        visible = checkpoints.latest(records, self.expected)
        if (record["parent"] != session["base"] or record["household_id"] != session["household_id"]
                or visible not in (record["parent"], digest)
                or visible and records[visible]["household_id"] != record["household_id"]):
            raise CheckpointError("The project changed. Preserve this pending scratch and resume the current "
                                  "checkpoint in clean scratch. Inspect the original request before any retry.")

    def finish(self, session):
        """Seal local state, then publish it before a result leaves the runner."""
        record = session.get("candidate")
        if record is None:
            meta, _release, build = self.runtime()
            with tempfile.TemporaryDirectory(dir=self.root) as staging:
                stage = Path(staging)
                with file_lock(self.home / ".installer.lock"), install.offline(meta):
                    install.backup(meta, stage / "backup")
                archive = checkpoints.create_archive(stage / "backup", stage / "backup.zip")
                (stage / "backup.zip").replace(self.payload)
            record = {"format": 1, "household_id": session["household_id"], "parent": session["base"],
                      "archive": archive, "build": build}
            session["candidate"] = record
            install.write_json(self.binding, session)
        checkpoints.validate_manifest(record)
        digest = checkpoints.manifest_id(record)
        self.check_publication(session, record, digest)
        with tempfile.TemporaryDirectory(dir=self.root) as staging:
            document = Path(staging) / "checkpoint.json"
            document.write_bytes(checkpoints.encode(record))
            checkpoints.publish_file(self.project, f"backup-{record['archive']}.zip", self.payload, record["archive"])
            # The shared project may have advanced during a large upload.
            self.check_publication(session, record, digest)
            checkpoints.publish_file(self.project, f"checkpoint-{digest}.json", document, digest, checkpoints.MAX_RECORD)
        visible, _current = self.head()
        if visible != digest:
            raise CheckpointError("This request was published and the project advanced. Use resume and the original request ID.")
        session.update(base=digest, pending=None, candidate=None)
        install.write_json(self.binding, session)
        self.payload.unlink(missing_ok=True)
        return digest, record

    def result(self, digest, record, **fields):
        return {"ok": True, "host": "claude-duet", "checkpoint": digest, "build": record["build"],
                "household_id": record["household_id"], **fields}

    def execute(self, options):
        if options.action in {"init", "resume", "update"}:
            return self.bootstrap(options), 0
        if options.action == "recover":
            session = self.session()
            if not session["pending"]:
                _session, digest, record = self.ready()
                return self.result(digest, record, status="ready"), 0
            request_id = session["pending"]
            return self.result(*self.finish(session), status="recovered", original_request_id=request_id), 0

        session, digest, record = self.ready()
        if options.action == "tools":
            result, code = self.foreground("tools")
        elif options.action == "receipt":
            result, code = self.foreground("receipt", options.request_id)
        else:
            output = []
            if options.action == "store-result":
                from on_demand import _json

                raw = sys.stdin.buffer.read(cli.MAX_INPUT + 1)
                if len(raw) > cli.MAX_INPUT:
                    raise CheckpointError("The store observation exceeds the size limit.")
                request = _json(raw)
                if not isinstance(request, dict):
                    raise CheckpointError("Use one structured observation for a Duet store result.")
            else:
                request = cli.read_request(sys.stdin.buffer)
            if options.action == "call":
                foreground.validate_duet_request(request)
                for kind in ("image_output", "delivery_output"):
                    path = getattr(options, kind)
                    if path is not None:
                        path = canonical(path)
                        if any(not separate(path, protected) for protected in (self.root, self.project, SOURCE)):
                            raise CheckpointError("Choose an output file outside the household, program and checkpoint paths.")
                        output.extend(("--" + kind.replace("_", "-"), path))
            self.begin(session, options.request_id)
            result, code = self.foreground(options.action, options.request_id, *output, request=request)
            if options.action == "store-result" and result.get("status") == "store_read_not_found":
                # Receipt lookup failed before creating or changing a record.
                session["pending"] = None
                install.write_json(self.binding, session)
            else:
                digest, record = self.finish(session)
        return self.result(digest, record, **result), code


def parser():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--project", type=Path, required=True, help="exact private project subdirectory")
    options.add_argument("--expect", type=checkpoints.sha256, help="last confirmed checkpoint SHA-256")
    options.add_argument("--scratch", type=Path, help="private task-local scratch, required for household commands")
    actions = options.add_subparsers(dest="action", required=True)
    initial = actions.add_parser("init")
    initial.add_argument("--uv")
    origin = initial.add_mutually_exclusive_group(required=True)
    origin.add_argument("--household")
    origin.add_argument("--backup", type=Path)
    actions.add_parser("resume").add_argument("--uv")
    actions.add_parser("update").add_argument("--uv")
    actions.add_parser("history")
    extract = actions.add_parser("extract")
    extract.add_argument("checkpoint", type=checkpoints.sha256)
    extract.add_argument("destination", type=Path)
    actions.add_parser("tools")
    actions.add_parser("recover")
    actions.add_parser("receipt").add_argument("request_id", type=foreground.request_id)
    actions.add_parser("store").add_argument("request_id", type=foreground.request_id)
    actions.add_parser("store-result").add_argument("request_id", type=foreground.request_id)
    command = actions.add_parser("call")
    command.add_argument("request_id", type=foreground.request_id)
    cli.output_options(command)
    return options


def main():
    os.umask(0o077)
    options = parser().parse_args()
    try:
        project = canonical(options.project)
        if options.action == "history":
            if not project.is_dir():
                raise CheckpointError("The named private project does not exist.")
            records = checkpoints.history(project)
            try:
                head = checkpoints.latest(records, options.expect)
                if head is not None:
                    checkpoints.verify_archive(project, records[head])
                result = {"ok": True, "checkpoint": head, "history": records}
            except CheckpointError as exc:
                result = {"ok": False, "error": str(exc), "history": records}
            code = 0 if result["ok"] else 1
        elif options.action == "extract":
            record = checkpoints.read_manifest(project, options.checkpoint)
            destination = canonical(options.destination)
            if not separate(project, destination) or not separate(SOURCE, destination):
                raise CheckpointError("Extract to a new private path outside the project and source.")
            checkpoints.extract(project, record, destination)
            result, code = {"ok": True, "checkpoint": options.checkpoint, "status": "backup_extracted"}, 0
        else:
            if options.scratch is None:
                raise CheckpointError("Pass --scratch with an owner-only directory on the task's local disk.")
            household = Household(options)
            with household.lock():
                result, code = household.execute(options)
    except (CheckpointError, OwnershipLockTimeout, RuntimeError, ValueError, KeyError, BadZipFile,
            OSError, subprocess.SubprocessError, RecursionError) as exc:
        error = str(exc) if isinstance(exc, CheckpointError) else (
            "Duet could not complete the command. Preserve the project and original scratch. "
            "For an interrupted call, use recover and its original request ID.")
        result, code = {"ok": False, "error": error}, 1
        if hasattr(options, "request_id"):
            result["request_id"] = options.request_id
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

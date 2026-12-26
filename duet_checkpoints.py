"""Immutable household checkpoints on Duet's project-file mount."""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile

from on_demand import MAX_HOUSEHOLD_STATE, _json


SHA = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
MAX_RECORD = 16 * 1024
MAX_STATE = MAX_HOUSEHOLD_STATE
MAX_BACKUP = 2 * 1024**3
MAX_ENTRIES = 100_000


class CheckpointError(ValueError):
    pass


def sha256(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise CheckpointError("Use the full SHA-256 from the original checkpoint receipt.")
    return value


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


@contextmanager
def regular_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise CheckpointError("A checkpoint component is irregular or exceeds its size limit.")
        yield stream


def file_hash(path, limit=MAX_BACKUP):
    with regular_file(path, limit) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    with regular_file(path, MAX_RECORD) as stream:
        raw = stream.read(MAX_RECORD + 1)
    if len(raw) > MAX_RECORD:
        raise CheckpointError("Checkpoint metadata exceeds its size limit.")
    return _json(raw)


def manifest_id(record):
    return hashlib.sha256(encode(record)).hexdigest()


def validate_manifest(record):
    if (not isinstance(record, dict)
            or set(record) != {"format", "household_id", "parent", "archive", "build"}
            or type(record["format"]) is not int or record["format"] != 1):
        raise CheckpointError("Unknown checkpoint format.")
    if str(uuid.UUID(record["household_id"])) != record["household_id"]:
        raise CheckpointError("Invalid checkpoint household identifier.")
    sha256(record["archive"])
    if record["parent"] is not None:
        sha256(record["parent"])
    build = record["build"]
    if (not isinstance(build, dict) or set(build) != {"source_commit", "source_sha256", "release_tag"}
            or not isinstance(build["source_commit"], str) or not COMMIT.fullmatch(build["source_commit"])
            or (build["release_tag"] is not None and (not isinstance(build["release_tag"], str)
                or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", build["release_tag"])))):
        raise CheckpointError("The checkpoint has no exact program build.")
    sha256(build["source_sha256"])
    return record


def read_manifest(project, digest):
    sha256(digest)
    try:
        path = project / f"checkpoint-{digest}.json"
        with regular_file(path, MAX_RECORD) as stream:
            raw = stream.read(MAX_RECORD + 1)
        if len(raw) > MAX_RECORD or hashlib.sha256(raw).hexdigest() != digest:
            raise CheckpointError("Invalid checkpoint digest.")
        return validate_manifest(_json(raw))
    except (AttributeError, TypeError, ValueError, OSError, RecursionError):
        raise CheckpointError("A checkpoint manifest is unreadable. Preserve the project files and recover from a verified copy.") from None


def history(project):
    digests = (path.name.removeprefix("checkpoint-").removesuffix(".json")
               for path in project.glob("checkpoint-*.json"))
    return {digest: read_manifest(project, digest) for digest in digests}


def latest(records, expected=None):
    if not records:
        if expected is None:
            return None
        raise CheckpointError("This copy lacks the previously confirmed checkpoint. Reopen the original project or retrieve the newer files.")
    parents = {record["parent"] for record in records.values()}
    heads = records.keys() - parents
    if len(heads) != 1 or len({record["household_id"] for record in records.values()}) != 1:
        raise CheckpointError("The project does not have one current revision. Inspect history and extract each candidate before resuming.")
    head = next(iter(heads))
    cursor, seen = head, set()
    while cursor is not None:
        if cursor in seen or cursor not in records:
            raise CheckpointError("A checkpoint ancestor is missing or invalid. Recover the original project files.")
        seen.add(cursor)
        cursor = records[cursor]["parent"]
    if len(seen) != len(records) or (expected is not None and expected not in seen):
        raise CheckpointError("This copy lacks the previously confirmed checkpoint. Reopen the original project or retrieve the newer files.")
    return head


def archive_path(project, record):
    return project / f"backup-{record['archive']}.zip"


def verify_archive(project, record):
    try:
        valid = file_hash(archive_path(project, record)) == record["archive"]
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise CheckpointError("The current backup is missing or failed its checksum. Recover the current project files.")


def publish_file(project, name, source, digest, limit=MAX_BACKUP):
    """Verify closed files before making them visible as published objects."""
    final = project / name
    if os.path.lexists(final):
        if file_hash(final, limit) != digest:
            raise CheckpointError("An existing checkpoint component has different bytes. Preserve it for recovery.")
        return
    pending = project / f".partial-{uuid.uuid4().hex}"
    with regular_file(source, limit) as original, pending.open("xb") as target:
        shutil.copyfileobj(original, target, 1024 * 1024)
        target.flush()
        os.fsync(target.fileno())
    if file_hash(pending, limit) != digest:
        raise CheckpointError("The mounted project did not return the published bytes.")
    # Both names are in the same project directory. The destination is content
    # addressed, so another publisher of the same object has identical bytes.
    # Do not require directory fsync, hard links, or a shared advisory lock.
    pending.rename(final)
    if file_hash(final, limit) != digest:
        raise CheckpointError("The mounted project did not return the final checkpoint bytes.")


def validate_backup(backup):
    from recipe_libraries import RecipeLibraryError, normalize_library_configuration
    from recipes import RecipeStore

    if not stat.S_ISDIR(backup.lstat().st_mode):
        raise CheckpointError("Use the original regular installer backup directory.")
    marker = read_json(backup / "backup.json")
    config = read_json(backup / "config.json")
    if (not isinstance(marker, dict) or marker.get("format") != 1 or marker.get("complete") is not True
            or not stat.S_ISDIR((backup / "state").lstat().st_mode)):
        raise CheckpointError("Use an exact complete Meal Concierge installer backup.")
    # Bootstrap imports only a store-free bank with its built-in recipe library.
    # External credentials, browser state, and connected runtimes stay with
    # their original owner and are never converted into a second installation.
    allowed = {"provider", "household", "instance", "confirmation_policy", "primary_recipe_library_id",
               "recipe_libraries", "profile_overrides", "initial_store_choice", "vipps_phone_number",
               "email_automation_profile", "checkout_payment"}
    try:
        libraries = normalize_library_configuration(config) if isinstance(config, dict) else {}
    except RecipeLibraryError:
        libraries = {}
    if (not isinstance(config, dict) or set(config) - allowed or config.get("provider") != "none"
            or not isinstance(config.get("household"), str) or not config["household"].strip()
            or libraries.get("recipe_libraries") != [
                {"library_id": "builtin", "provider": "builtin", "read_only": False}]
            or any(config.get(field) is not None for field in (
                "vipps_phone_number", "email_automation_profile", "checkout_payment"))):
        raise CheckpointError("Use a private backup of a provider-none household with a built-in recipe bank. "
                              "Keep connected households on their original installation.")
    state_dir = backup / "state"
    try:
        with regular_file(state_dir / "state.json", MAX_STATE) as stream:
            raw = stream.read(MAX_STATE + 1)
        state = _json(raw)
        bank = state_dir / "recipes.sqlite3"
        with regular_file(bank, MAX_BACKUP) as stream:
            header = stream.read(100)
            size = os.fstat(stream.fileno()).st_size
        if (len(raw) > MAX_STATE or not isinstance(state, dict) or state.get("household") != config["household"]
                or state.get("provider", "none") != "none"
                or not isinstance(state.get("profile"), dict)
                or len(header) != 100 or header[:16] != b"SQLite format 3\x00"):
            raise ValueError("Invalid state or recipe bank.")
        page_size = int.from_bytes(header[16:18], "big")
        page_size = 65536 if page_size == 1 else page_size
        if not 512 <= page_size <= 65536 or page_size & (page_size - 1) or size % page_size:
            raise ValueError("Truncated SQLite recipe bank.")
        # Verify identity and the original schema before the installer can
        # initialize missing tables. This never writes to the input backup.
        with closing(sqlite3.connect(bank.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            metadata = RecipeStore._metadata(db)
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recipes'").fetchone()
            if not metadata or metadata.get("household") != config["household"] or not table:
                raise ValueError("Missing or mismatched recipe bank.")
            db.execute("SELECT id, revision, document FROM recipes LIMIT 0")
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        raise CheckpointError("The backup must contain its original household state and complete SQLite recipe bank.") from None


def create_archive(backup, target):
    validate_backup(backup)
    count, total = 2, 0
    with target.open("xb") as stream, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        # The original install path is task-local. Restore needs only the
        # completion marker, config, and the exact offline state tree.
        archive.writestr("backup.json", encode({"format": 1, "complete": True}))
        archive.write(backup / "config.json", "config.json")
        for directory, dirs, files in os.walk(backup / "state", followlinks=False):
            for name in sorted(dirs + files):
                path = Path(directory) / name
                info = path.lstat()
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise CheckpointError("A backup contains a link or special file.")
                count += 1
                total += info.st_size if stat.S_ISREG(info.st_mode) else 0
                if count > MAX_ENTRIES or total > MAX_BACKUP:
                    raise CheckpointError("The household exceeds the checkpoint backup limits.")
                archive.write(path, path.relative_to(backup).as_posix())
    with regular_file(target, MAX_BACKUP) as stream:
        os.fsync(stream.fileno())
        return hashlib.file_digest(stream, "sha256").hexdigest()


def extract(project, record, destination):
    """Restore only an independently verified, ordinary installer backup tree."""
    path = archive_path(project, record)
    with regular_file(path, MAX_BACKUP) as mounted, tempfile.TemporaryFile(dir=destination.parent) as stream:
        checksum, size = hashlib.sha256(), 0
        for chunk in iter(lambda: mounted.read(1024 * 1024), b""):
            size += len(chunk)
            if size > MAX_BACKUP:
                raise CheckpointError("The backup exceeds its size limit.")
            stream.write(chunk)
            checksum.update(chunk)
        if checksum.hexdigest() != record["archive"]:
            raise CheckpointError("The current backup failed its checksum. Preserve the project files and restore the exact backup bytes.")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(row.file_size for row in entries) > MAX_BACKUP:
                raise CheckpointError("The backup expands beyond the checkpoint limits.")
            names = set()
            for row in entries:
                name = row.filename.removesuffix("/")
                parts = PurePosixPath(name).parts
                kind = stat.S_IFMT(row.external_attr >> 16)
                if (not parts or PurePosixPath(name).as_posix() != name or ".." in parts
                        or name.startswith("/") or "\\" in name or ":" in name or name in names
                        or kind != (stat.S_IFDIR if row.is_dir() else stat.S_IFREG)
                        and kind != 0
                        or not (parts[0] == "state" and (len(parts) > 1 or row.is_dir())
                                or name in {"config.json", "backup.json"} and not row.is_dir())):
                    raise CheckpointError("The project backup has an unexpected file layout.")
                names.add(name)
            if not {"config.json", "backup.json", "state/state.json", "state/recipes.sqlite3"} <= names:
                raise CheckpointError("The project backup is incomplete.")
            destination.mkdir(mode=0o700)
            for row in entries:
                output = destination / row.filename
                if row.is_dir():
                    output.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with output.open("xb") as target, archive.open(row) as source:
                        shutil.copyfileobj(source, target, 1024 * 1024)
    validate_backup(destination)

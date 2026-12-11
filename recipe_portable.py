"""Versioned, bounded recipe-pack framing shared by the builder and importer.

The codec grants no source trust. The installer either selects a trusted
publisher release descriptor or derives a digest-bound descriptor from an
explicitly selected local collection before calling the bank application API.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import sqlite3
import tempfile
from typing import Any, BinaryIO, Iterator, Mapping
import unicodedata
import zipfile
import zlib

from recipes import MAX_IMPORT_RECORDS, MAX_RECIPE_BYTES, RecipeError


FORMAT = "meal-concierge-recipes"
FORMAT_VERSION = 1
DEFAULT_COLLECTION_DISPLAY_NAME = "Optional Recipe Collection"
AUTHORITATIVE_MEMBERSHIP = "authoritative"
OFFICIAL_PACK_KIND = "bundled"
LOCAL_PACK_KIND = "collection"
# Local collections must not reuse a publisher's reserved pack identity.
PUBLISHER_RECIPE_PACK_IDS = ("wikibooks-themealdb-en",)
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * MAX_ARCHIVE_BYTES
PACK_EXPANSION_ALLOWANCE = 16 * 1024 * 1024
PACK_EXPANSION_RATIO = 100
MAX_RECORDS_BYTES = 512 * 1024 * 1024
MAX_RECORD_BYTES = 2 * MAX_RECIPE_BYTES
MAX_ASSET_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_PRIVATE_RECORDS = 100_000
MAX_PRIVATE_ENTRY_BYTES = 64 * 1024 * 1024
MAX_MEMBERS = MAX_IMPORT_RECORDS + 4
CHUNK_BYTES = 128 * 1024
_ASSET = re.compile(r"assets/([0-9a-f]{64})\.jpg\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ASSET_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ASSET_ID_BYTES = re.compile(rb"sha256:[0-9a-f]{64}")
_PACK_METADATA_DIRECTORY = re.compile(r"[0-9a-f]{64}\Z")
_PACK_METADATA_TEMPORARY = re.compile(r"\.pack-[0-9a-f]{32}\Z")
_PACK_METADATA_FILES = {
    "manifest.json", "attribution.json", "coverage.json", "status.json", "results.json",
}
_STATE_BACKUP = re.compile(r"state-v[1-9][0-9]*\.backup\.json\Z")
_RECIPE_BACKUP = re.compile(r"recipes-v[1-9][0-9]*\.backup\.sqlite3\Z")


def canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise RecipeError("portable recipe JSON is invalid") from exc


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RecipeError("portable JSON contains duplicate keys")
        result[key] = value
    return result


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise RecipeError("portable recipe JSON is invalid") from exc


def _limit(name: str) -> int:
    if name == "manifest.json":
        return MAX_MANIFEST_BYTES
    if name == "records.jsonl":
        return MAX_RECORDS_BYTES
    if name in {"attribution.json", "coverage.json"}:
        return MAX_REPORT_BYTES
    if _ASSET.fullmatch(name):
        return MAX_ASSET_BYTES
    raise RecipeError("portable archive has an unsupported member path")


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or any(
        ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value
    ):
        raise RecipeError(f"portable {field} is invalid")
    return value


def _manifest(value: Any) -> dict:
    if not isinstance(value, dict) or value.get("format") != FORMAT or type(value.get("format_version")) is not int or value["format_version"] != FORMAT_VERSION:
        raise RecipeError("unsupported portable recipe format")
    if value.get("kind") not in {OFFICIAL_PACK_KIND, LOCAL_PACK_KIND}:
        raise RecipeError("private recipes require the explicit private archive API")
    if value["kind"] == LOCAL_PACK_KIND and (
        type(value.get("pack_revision")) is not int
        or not 1 <= value["pack_revision"] <= 2**63 - 1
    ):
        raise RecipeError("portable collection pack_revision must be a positive integer")
    if value["kind"] == OFFICIAL_PACK_KIND and "pack_revision" in value:
        raise RecipeError("bundled packs cannot declare a collection pack_revision")
    for field in ("pack_id", "pack_version", "normalizer_version"):
        _text(value.get(field), field)
        if field != "normalizer_version" and len(value[field]) > 128:
            raise RecipeError(f"portable {field} exceeds the bank metadata limit")
    if value.get("display_name") is not None:
        display_name = _text(value["display_name"], "display_name")
        if unicodedata.normalize("NFC", display_name).strip() != display_name:
            raise RecipeError("portable display_name must use canonical text")
    membership_mode = value.get("membership_mode")
    if membership_mode is not None and (
        not isinstance(membership_mode, str)
        or membership_mode not in {"merge", AUTHORITATIVE_MEMBERSHIP}
    ):
        raise RecipeError("portable membership_mode is invalid")
    if type(value.get("recipe_schema_version")) is not int or value["recipe_schema_version"] not in {1, 2}:
        raise RecipeError("unsupported portable recipe schema")
    count = value.get("records_count")
    if type(count) is not int or not 0 <= count <= MAX_IMPORT_RECORDS:
        raise RecipeError("portable recipe count is invalid")
    validate_withdrawals(value.get("withdrawals", {}))
    _inventory(value)
    return value


def validate_withdrawals(value):
    """Cumulative stable IDs and publisher explanations, never executable policy."""
    if not isinstance(value, dict) or len(value) > MAX_IMPORT_RECORDS:
        raise RecipeError("withdrawals must be a bounded object keyed by stable recipe ID")
    for identity, item in value.items():
        if (not isinstance(identity, str) or not 1 <= len(identity) <= 256
                or unicodedata.normalize("NFC", identity).strip() != identity
                or not isinstance(item, dict) or set(item) != {"category", "reason"}
                or not isinstance(item["category"], str) or item["category"] not in {"quality", "rights", "duplicate", "other"}
                or not isinstance(item["reason"], str) or (not item["reason"].strip() or len(item["reason"]) > 300)):
            raise RecipeError("withdrawal needs a stable ID, category and short nonempty reason")
    return value


def _inventory(value: dict) -> None:
    files = value.get("files")
    if not isinstance(files, list) or not 1 <= len(files) < MAX_MEMBERS:
        raise RecipeError("portable file inventory is invalid")
    seen = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "bytes", "sha256"}:
            raise RecipeError("portable file inventory is invalid")
        name = item["path"]
        if not isinstance(name, str) or name == "manifest.json" or name in seen:
            raise RecipeError("portable file inventory has duplicate/invalid paths")
        maximum = _limit(name)
        if type(item["bytes"]) is not int or not 0 <= item["bytes"] <= maximum:
            raise RecipeError("portable file size is invalid")
        if not isinstance(item["sha256"], str) or not _DIGEST.fullmatch(item["sha256"]):
            raise RecipeError("portable file digest is invalid")
        match = _ASSET.fullmatch(name)
        if match and match[1] != item["sha256"]:
            raise RecipeError("portable asset name does not match its digest")
        seen.add(name)
        total += item["bytes"]
    if "records.jsonl" not in seen or total > MAX_EXPANDED_BYTES:
        raise RecipeError("portable archive inventory is incomplete or oversized")


@contextmanager
def _regular_file(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise RecipeError("portable input must be a regular file")
            yield handle
    except OSError as exc:
        raise RecipeError("portable input is unavailable") from exc


def _directory_bound(handle: BinaryIO) -> None:
    """Reject huge/multidisk/ZIP64 directories before ZipFile allocates entries."""
    handle.seek(0, 2)
    size = handle.tell()
    if size > MAX_ARCHIVE_BYTES:
        raise RecipeError("portable archive is too large")
    handle.seek(max(0, size - 65557))
    tail = handle.read(65557)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise RecipeError("portable archive directory is missing")
    if offset >= 20 and tail[offset - 20:offset - 16] == b"PK\x06\x07":
        raise RecipeError("portable ZIP64 archives are unsupported")
    _, disk, cd_disk, disk_count, count, cd_size, cd_offset, comment = struct.unpack("<4s4H2LH", tail[offset:offset + 22])
    if disk or cd_disk or disk_count != count or count > MAX_MEMBERS or cd_size > MAX_MANIFEST_BYTES or cd_offset + cd_size > size or offset + 22 + comment != len(tail):
        raise RecipeError("portable archive directory is invalid or oversized")
    actual_start = size - len(tail) + offset - cd_size
    if actual_start != cd_offset or actual_start < 0:
        raise RecipeError("portable archive directory offset differs")
    handle.seek(actual_start)
    directory = handle.read(cd_size)
    position = actual_count = 0
    while position < len(directory):
        if len(directory) - position < 46 or directory[position:position + 4] != b"PK\x01\x02":
            raise RecipeError("portable archive directory entry is invalid")
        if struct.unpack_from("<H", directory, position + 6)[0] >= 45:
            raise RecipeError("portable ZIP64/member version is unsupported")
        if struct.unpack_from("<H", directory, position + 34)[0]:
            raise RecipeError("portable multidisk members are unsupported")
        name_bytes, extra_bytes, comment_bytes = struct.unpack_from("<3H", directory, position + 28)
        position += 46 + name_bytes + extra_bytes + comment_bytes
        actual_count += 1
        if actual_count > MAX_MEMBERS or position > len(directory):
            raise RecipeError("portable archive directory entries are oversized")
    if actual_count != count:
        raise RecipeError("portable archive directory count differs")
    handle.seek(0)


def _reject_zip64_extra(extra: bytes) -> None:
    while extra:
        if len(extra) < 4:
            raise RecipeError("portable ZIP extra field is invalid")
        field, size = struct.unpack("<HH", extra[:4])
        if field == 1:
            raise RecipeError("portable ZIP64 members are unsupported")
        if len(extra) < size + 4:
            raise RecipeError("portable ZIP extra field is truncated")
        extra = extra[size + 4:]


def _check_local_header(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> None:
    archive.fp.seek(info.header_offset)
    header = archive.fp.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise RecipeError("portable ZIP local header is invalid")
    fields = struct.unpack("<4s5H3L2H", header)
    if fields[1] >= 45:
        raise RecipeError("portable ZIP64/member version is unsupported")
    archive.fp.read(fields[-2])
    _reject_zip64_extra(archive.fp.read(fields[-1]))


class PortableArchive:
    """A validated file inventory; all reads stay inside the opened ZIP handle."""

    _validate_manifest = staticmethod(_manifest)

    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.entries = {}
        total = 0
        for info in archive.infolist():
            name = info.filename
            maximum = _limit(name)
            if info.extract_version >= 45:
                raise RecipeError("portable ZIP64/member version is unsupported")
            _reject_zip64_extra(info.extra)
            mode = info.external_attr >> 16
            if name != info.orig_filename or name in self.entries or info.is_dir() or stat.S_IFMT(mode) not in {0, stat.S_IFREG} or info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise RecipeError("portable archive contains an unsafe member")
            if info.file_size < 0 or info.file_size > maximum:
                raise RecipeError("portable archive member is oversized")
            self.entries[name] = info
            total += info.file_size
        if not 2 <= len(self.entries) <= MAX_MEMBERS or total > MAX_EXPANDED_BYTES or "manifest.json" not in self.entries:
            raise RecipeError("portable archive is incomplete or oversized")
        self.manifest = self._validate_manifest(_json(self._read("manifest.json")))
        self.inventory = {item["path"]: item for item in self.manifest["files"]}
        if set(self.entries) != {"manifest.json", *self.inventory}:
            raise RecipeError("portable archive inventory differs from its contents")
        for name, item in self.inventory.items():
            if item["bytes"] != self.entries[name].file_size:
                raise RecipeError("portable archive declared size differs")

    def chunks(self, name: str) -> Iterator[bytes]:
        if name not in self.entries:
            raise RecipeError("portable archive member is missing")
        digest = hashlib.sha256()
        size = 0
        try:
            _check_local_header(self.archive, self.entries[name])
            with self.archive.open(self.entries[name]) as handle:
                while chunk := handle.read(CHUNK_BYTES):
                    size += len(chunk)
                    if size > _limit(name):
                        raise RecipeError("portable archive expansion is oversized")
                    digest.update(chunk)
                    yield chunk
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, EOFError, zlib.error) as exc:
            raise RecipeError("portable archive member is corrupt") from exc
        if name != "manifest.json":
            expected = self.inventory[name]
            if size != expected["bytes"] or digest.hexdigest() != expected["sha256"]:
                raise RecipeError("portable archive member checksum differs")

    def _read(self, name: str) -> bytes:
        return b"".join(self.chunks(name))

    def read_asset(self, asset_id: str) -> bytes:
        if not isinstance(asset_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset_id):
            raise RecipeError("portable asset identifier is invalid")
        return self._read(f"assets/{asset_id[7:]}.jpg")

    def _check_pack_budget(self):
        # Bound disproportionate expansion across members before reading any payload.
        # Ordinary records often repeat schema keys. Allow small, repetitive packs.
        excess = sum(max(0, info.file_size - PACK_EXPANSION_RATIO * info.compress_size)
                     for info in self.entries.values())
        if excess > PACK_EXPANSION_ALLOWANCE:
            raise RecipeError("recipe pack expansion exceeds the processing budget")

    def verify(self) -> dict:
        """Complete integrity pass before bank mutation; no archive extraction."""
        self._check_pack_budget()
        for name in self.inventory:
            if name == "records.jsonl":
                continue  # records() consumes and checks this stream.
            for _ in self.chunks(name):
                pass
        count = sum(1 for _ in self.records())
        return self._verified_counts(count)

    def _verified_counts(self, count: int) -> dict:
        return {"records_count": count, "files_count": len(self.entries),
                "expanded_bytes": sum(info.file_size for info in self.entries.values())}

    def records(self) -> Iterator[dict]:
        pending = b""
        count = 0
        identities = set()
        for chunk in self.chunks("records.jsonl"):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if not line or len(line) > MAX_RECORD_BYTES:
                    raise RecipeError("portable record line is empty or oversized")
                value = _json(line)
                if not isinstance(value, dict) or set(value) != {"recipe_id", "status", "recipe"}:
                    raise RecipeError("portable record envelope is invalid")
                identity = _text(value["recipe_id"], "recipe_id")
                if identity in identities:
                    raise RecipeError("portable recipe identity is duplicated")
                identities.add(identity)
                recipe = value["recipe"]
                if not isinstance(value["status"], str) or value["status"] not in {"ready", "draft"} or not isinstance(recipe, dict) or type(recipe.get("schema_version")) is not int or recipe["schema_version"] != self.manifest["recipe_schema_version"] or len(canonical_bytes(recipe)) > MAX_RECIPE_BYTES:
                    raise RecipeError("portable recipe document/status is invalid")
                image = recipe.get("image")
                if image is not None:
                    asset_id = image.get("asset_id") if isinstance(image, dict) else None
                    if not isinstance(asset_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset_id) or f"assets/{asset_id[7:]}.jpg" not in self.inventory:
                        raise RecipeError("portable recipe references a missing asset")
                count += 1
                if count > self.manifest["records_count"]:
                    raise RecipeError("portable archive has extra recipes")
                yield value
            if len(pending) > MAX_RECORD_BYTES:
                raise RecipeError("portable record line is oversized")
        if pending or count != self.manifest["records_count"]:
            raise RecipeError("portable records are truncated or count differs")


@contextmanager
def open_archive(path: Path | str):
    try:
        with _regular_file(Path(path)) as handle:
            _directory_bound(handle)
            with zipfile.ZipFile(handle) as archive:
                yield PortableArchive(archive)
    except (zipfile.BadZipFile, EOFError, UnicodeError, struct.error, NotImplementedError) as exc:
        raise RecipeError("portable archive is invalid") from exc


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def write_archive(destination: Path | str, manifest: Mapping, files: Mapping[str, Path]) -> dict:
    """Package caller-selected regular files; refuse replacement, then self-verify.

    Source paths are explicit local builder inputs, never paths from a manifest.
    Managed JPEG bytes must already have passed RecipeAssets. This writer makes
    no publication/rights decision and never copies directories implicitly.
    """
    return _write_archive(destination, manifest, files, _manifest, open_archive)


def _write_archive(destination, manifest, files, validate_manifest, opener) -> dict:
    value = dict(manifest)
    value["files"] = []
    for name, path in sorted(files.items()):
        maximum = _limit(name)
        if name == "manifest.json":
            raise RecipeError("manifest must not inventory itself")
        size = 0
        digest = hashlib.sha256()
        with _regular_file(Path(path)) as handle:
            while chunk := handle.read(CHUNK_BYTES):
                size += len(chunk)
                if size > maximum:
                    raise RecipeError("portable builder input is oversized")
                digest.update(chunk)
        value["files"].append({"path": name, "bytes": size, "sha256": digest.hexdigest()})
    validate_manifest(value)
    encoded = canonical_bytes(value)
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise RecipeError("portable manifest is oversized")
    output = Path(destination)
    created = False
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=False) as archive:
                archive.writestr(_zip_info("manifest.json"), encoded, compresslevel=6)
                for item in value["files"]:
                    with _regular_file(Path(files[item["path"]])) as source, archive.open(_zip_info(item["path"]), "w") as target:
                        size = 0
                        while chunk := source.read(CHUNK_BYTES):
                            size += len(chunk)
                            if size > item["bytes"]:
                                raise RecipeError("portable builder input changed")
                            target.write(chunk)
                            if handle.tell() > MAX_ARCHIVE_BYTES:
                                raise RecipeError("portable output is oversized")
            handle.flush()
            os.fsync(handle.fileno())
        with opener(output) as archive:
            archive.verify()
        return value
    except BaseException:
        if created:
            output.unlink(missing_ok=True)
        raise


def _private_manifest(value: Any) -> dict:
    fields = {"format", "format_version", "kind", "private_schema_version", "recipes_count", "records_count", "files"}
    if isinstance(value, dict) and value.get("private_schema_version") == 4:
        fields.add("pack_deletions")
        rows = value.get("pack_deletions")
        if not isinstance(rows, list) or len(rows) > MAX_IMPORT_RECORDS:
            raise RecipeError("private deletion inventory exceeds its bound")
        seen = set()
        for row in rows:
            required = {"entry_origin", "pack_id", "pack_recipe_id", "source_digest", "deletion_id"}
            if (not isinstance(row, dict) or set(row) != required
                    or row["entry_origin"] not in ("bundled", "collection")
                    or not isinstance(row["source_digest"], str) or not _DIGEST.fullmatch(row["source_digest"])
                    or not isinstance(row["deletion_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", row["deletion_id"])):
                raise RecipeError("private collection deletion is invalid")
            key = (_private_identity(row["pack_id"], "pack_id", 128),
                   _private_identity(row["pack_recipe_id"], "pack_recipe_id", 256))
            if key in seen:
                raise RecipeError("private collection deletion is duplicated")
            seen.add(key)
    if (not isinstance(value, dict) or set(value) != fields or value["format"] != FORMAT
            or type(value["format_version"]) is not int or value["format_version"] != FORMAT_VERSION
            or value["kind"] != "private" or type(value["private_schema_version"]) is not int
            or value["private_schema_version"] not in {1, 2, 3, 4}):
        raise RecipeError("unsupported private recipe format")
    for field, maximum in (("recipes_count", MAX_IMPORT_RECORDS), ("records_count", MAX_PRIVATE_RECORDS)):
        if type(value[field]) is not int or not 0 <= value[field] <= maximum:
            raise RecipeError("private recipe count is invalid")
    if value["records_count"] < 2 * value["recipes_count"]:
        raise RecipeError("private recipe history is incomplete")
    _inventory(value)
    if any(item["path"] != "records.jsonl" and not _ASSET.fullmatch(item["path"]) for item in value["files"]):
        raise RecipeError("private archive cannot contain installation reports")
    return value


def _private_text(value: Any, field: str, maximum: int = 200) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise RecipeError(f"private {field} is invalid")
    from recipe_import_readers import RecipeImportReaderError, _text as source_text
    try:
        source_text(value, "private recipe text", maximum)
    except RecipeImportReaderError as exc:
        raise RecipeError("private recipe text contains an unsafe URL; run --preview-private-url-remediation with the stopped installation") from exc
    return value


def _private_identity(value: Any, field: str, maximum: int) -> str:
    result = _private_text(value, field, maximum)
    if unicodedata.normalize("NFC", result).strip() != result:
        raise RecipeError("private identity must use canonical bank text")
    return result


def _private_entry(value: Any) -> dict:
    fields = {"type", "id", "revision", "status", "source_key", "created_at", "updated_at",
              "created_via", "entry_origin", "pack", "favorite"}
    if not isinstance(value, dict) or set(value) != fields or value["type"] != "entry":
        raise RecipeError("private entry envelope is invalid")
    _private_identity(value["id"], "id", 80)
    for field in ("created_at", "updated_at", "created_via"):
        _private_text(value[field], field)
    if type(value["revision"]) is not int or not 1 <= value["revision"] <= 2**63 - 1:
        raise RecipeError("private recipe revision is invalid")
    if value["status"] not in ("active", "draft", "archived") or value["entry_origin"] not in ("user", "bundled", "collection", "unknown"):
        raise RecipeError("private recipe status/origin is invalid")
    if value["source_key"] is not None:
        _private_text(value["source_key"], "source_key", 4096)
    pack = value["pack"]
    if value["entry_origin"] in {"bundled", "collection"}:
        if not isinstance(pack, dict) or set(pack) not in (
                {"pack_id", "recipe_id", "version", "baseline_hash"},
                {"pack_id", "recipe_id", "version", "baseline_hash", "status_provenance"}):
            raise RecipeError("private bundled origin is incomplete")
        for field in ("pack_id", "recipe_id", "version"):
            _private_identity(pack[field], field, 256 if field == "recipe_id" else 128)
        if not isinstance(pack["baseline_hash"], str) or not _DIGEST.fullmatch(pack["baseline_hash"]):
            raise RecipeError("private pack baseline is invalid")
        if "status_provenance" in pack:
            provenance = pack["status_provenance"]
            if (not isinstance(provenance, dict) or set(provenance) != {"applied_revision", "local_status"}
                    or type(provenance["applied_revision"]) is not int
                    or not 1 <= provenance["applied_revision"] <= value["revision"]
                    or type(provenance["local_status"]) is not bool):
                raise RecipeError("private pack status provenance is invalid")
    elif pack is not None:
        raise RecipeError("private non-pack recipe cannot have pack metadata")
    favorite = value["favorite"]
    if favorite is not None:
        if (not isinstance(favorite, dict) or set(favorite) != {"is_favorite", "favorite_revision", "created_at", "updated_at"}
                or type(favorite["is_favorite"]) is not bool or type(favorite["favorite_revision"]) is not int
                or not 1 <= favorite["favorite_revision"] <= 2**63 - 1):
            raise RecipeError("private favorite is invalid")
        for field in ("created_at", "updated_at"):
            _private_text(favorite[field], field)
    return value


def _private_revision(value: Any) -> dict:
    from recipes import _stored_recipe_document
    if (not isinstance(value, dict) or set(value) != {"type", "recipe_id", "revision", "status", "document", "created_at"}
            or value["type"] != "revision" or type(value["revision"]) is not int
            or not 1 <= value["revision"] <= 2**63 - 1 or value["status"] not in ("active", "draft", "archived")):
        raise RecipeError("private revision envelope is invalid")
    _private_identity(value["recipe_id"], "recipe_id", 80)
    _private_text(value["created_at"], "created_at")
    document = value["document"]
    if not isinstance(document, dict) or len(canonical_bytes(document)) > MAX_RECIPE_BYTES:
        raise RecipeError("private recipe document is invalid or oversized")
    _stored_recipe_document(canonical_bytes(document))
    from recipe_import_readers import RecipeImportReaderError, _text as source_text
    pending = [document]
    while pending:
        child = pending.pop()
        if isinstance(child, dict):
            pending.extend(child.values())
        elif isinstance(child, list):
            pending.extend(child)
        elif isinstance(child, str):
            try:
                source_text(child, "private recipe text", len(child))
            except RecipeImportReaderError as exc:
                raise RecipeError("private recipe text contains an unsafe URL; run --preview-private-url-remediation with the stopped installation") from exc
    return value


class PrivatePortableArchive(PortableArchive):
    """Explicit private recipe/history codec; opening grants no restore authority.

    Only recipe content and the four recipe tables are represented. Household
    identity, account principals, discovery references, operation journals and
    installer reports belong to the separate full-installation backup.
    """

    _validate_manifest = staticmethod(_private_manifest)

    def _rows(self) -> Iterator[tuple[dict, int]]:
        pending = b""
        count = 0
        for chunk in self.chunks("records.jsonl"):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if not line or len(line) > MAX_RECORD_BYTES:
                    raise RecipeError("private record line is empty or oversized")
                count += 1
                if count > self.manifest["records_count"]:
                    raise RecipeError("private archive has extra records")
                yield _json(line), len(line) + 1
            if len(pending) > MAX_RECORD_BYTES:
                raise RecipeError("private record line is oversized")
        if pending or count != self.manifest["records_count"]:
            raise RecipeError("private records are truncated or count differs")

    def recipe_entries(self) -> Iterator[dict]:
        """Yield {entry, revisions} groups, bounded to 64 MiB of encoded rows.

        Revisions stay in increasing original-number order; gaps are preserved.
        Call verify() completely before applying any group to a destination.
        """
        identities, source_keys = set(), set()
        pack_keys = {(row["pack_id"], row["pack_recipe_id"]) for row in self.manifest.get("pack_deletions", [])}
        entry = None
        revisions = []
        size = 0

        def complete():
            if (not revisions or revisions[-1]["revision"] != entry["revision"]
                    or revisions[-1]["status"] != entry["status"]
                    or revisions[-1]["created_at"] != entry["updated_at"]
                    or revisions[0]["created_at"] != entry["created_at"]):
                raise RecipeError("private recipe head/history differs")
            provenance = (entry["pack"] or {}).get("status_provenance")
            if provenance and not any(row["revision"] == provenance["applied_revision"] for row in revisions):
                raise RecipeError("private pack status provenance revision is missing")
            return {"entry": entry, "revisions": revisions}

        for row, row_size in self._rows():
            if isinstance(row, dict) and row.get("type") == "entry":
                if entry is not None:
                    yield complete()
                entry = _private_entry(row)
                if (
                    self.manifest["private_schema_version"] == 1
                    and entry["entry_origin"] == "collection"
                ):
                    raise RecipeError("private schema 1 cannot contain collection origin")
                if (self.manifest["private_schema_version"] < 3
                        and entry["pack"] and "status_provenance" in entry["pack"]):
                    raise RecipeError("pack status provenance requires private schema 3")
                if entry["id"] in identities:
                    raise RecipeError("private recipe identity is duplicated")
                identities.add(entry["id"])
                if len(identities) > self.manifest["recipes_count"]:
                    raise RecipeError("private archive has extra recipes")
                key = entry["source_key"]
                if key is not None:
                    if key in source_keys:
                        raise RecipeError("private source identity is duplicated")
                    source_keys.add(key)
                if entry["pack"] is not None:
                    key = (entry["pack"]["pack_id"], entry["pack"]["recipe_id"])
                    if key in pack_keys:
                        raise RecipeError("private pack identity is duplicated")
                    pack_keys.add(key)
                revisions, size = [], row_size
            else:
                row = _private_revision(row)
                if (entry is None or row["recipe_id"] != entry["id"] or row["revision"] > entry["revision"]
                        or (revisions and row["revision"] <= revisions[-1]["revision"])):
                    raise RecipeError("private revisions are misplaced or duplicated")
                size += row_size
                if size > MAX_PRIVATE_ENTRY_BYTES:
                    raise RecipeError("private recipe history is oversized")
                image = row["document"].get("image")
                if image and f"assets/{image['asset_id'][7:]}.jpg" not in self.inventory:
                    raise RecipeError("private revision references a missing asset")
                revisions.append(row)
        if entry is not None:
            yield complete()
        if len(identities) != self.manifest["recipes_count"]:
            raise RecipeError("private recipe count differs")

    def records(self) -> Iterator[dict]:
        for group in self.recipe_entries():
            yield group["entry"]
            yield from group["revisions"]

    def verify(self) -> dict:
        from recipe_assets import validate_managed
        for name in self.inventory:
            if match := _ASSET.fullmatch(name):
                validate_managed(self._read(name), "sha256:" + match[1])
            else:
                for _ in self.chunks(name):
                    pass
        count = sum(1 for _ in self.records())
        return {"recipes_count": self.manifest["recipes_count"], "records_count": count,
                "files_count": len(self.entries), "expanded_bytes": sum(info.file_size for info in self.entries.values())}


@contextmanager
def open_private_archive(path: Path | str):
    """Read private recipe state only through this explicitly selected API."""
    try:
        with _regular_file(Path(path)) as handle:
            _directory_bound(handle)
            with zipfile.ZipFile(handle) as archive:
                yield PrivatePortableArchive(archive)
    except (zipfile.BadZipFile, EOFError, UnicodeError, struct.error, NotImplementedError) as exc:
        raise RecipeError("private recipe archive is invalid") from exc


def write_private_archive(destination: Path | str, manifest: Mapping, files: Mapping[str, Path]) -> dict:
    """Create a mode-0600 private archive exclusively; validate every history/asset."""
    return _write_archive(destination, manifest, files, _private_manifest, open_private_archive)


@contextmanager
def _staged_private_archive(path: Path | str):
    """Freeze owner-selected bytes outside the destination before verification."""
    with tempfile.TemporaryDirectory(prefix=".private-restore-") as temporary:
        staged = Path(temporary) / "recipes.zip"
        digest, size = hashlib.sha256(), 0
        with _regular_file(Path(path)) as source:
            if os.fstat(source.fileno()).st_size > MAX_ARCHIVE_BYTES:
                raise RecipeError("private restore archive is oversized")
            descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as destination:
                while chunk := source.read(CHUNK_BYTES):
                    size += len(chunk)
                    if size > MAX_ARCHIVE_BYTES:
                        raise RecipeError("private restore archive is oversized")
                    destination.write(chunk)
                    digest.update(chunk)
        # No writable handle remains when any archive content is interpreted.
        os.chmod(staged, 0o400)
        with open_private_archive(staged) as archive:
            archive.verify()
            yield archive, digest.hexdigest()


def _restore_private_entries(archive: PrivatePortableArchive, store, archive_digest: str) -> dict:
    """Consume only the complete verified staging snapshot under offline locks."""
    from recipe_assets import RecipeAssetError
    report = {"kind": "private", "archive_sha256": archive_digest,
              "total": archive.manifest["recipes_count"], "processed": 0,
              "created": 0, "unchanged": 0, "conflicts": 0, "failed": 0}
    results, result_count, current = [], 0, None

    def remember(result):
        nonlocal result_count
        result_count += 1
        if len(results) < 100:
            results.append(result)

    try:
        for row in archive.manifest.get("pack_deletions", []):
            outcome = store.restore_pack_deletion(row)
            report["deletions_" + outcome] = report.get("deletions_" + outcome, 0) + 1
            if outcome == "conflict":
                report["conflicts"] += 1
                remember({"pack_recipe_id": row["pack_recipe_id"], "outcome": "conflict",
                          "reason": "local_entry_or_deletion_preserved"})
        for group in archive.recipe_entries():
            current = group["entry"]["id"]
            assets = {row["document"]["image"]["asset_id"] for row in group["revisions"]
                      if row["document"].get("image")}
            for asset_id in sorted(assets):
                store.assets.install_managed(asset_id, archive.read_asset(asset_id))
            outcome = store.restore_private_entry(group)
            category = {"created": "created", "unchanged": "unchanged", "conflict": "conflicts"}[outcome["outcome"]]
            report[category] += 1
            report["processed"] += 1
            result = {"recipe_id": current, "outcome": outcome["outcome"]}
            if outcome.get("reason"):
                result["reason"] = outcome["reason"]
            remember(result)
            current = None
    except (RecipeError, RecipeAssetError, OSError) as exc:
        report["failed"] = 1
        report["error"] = str(exc)[:500]
        report["unconfirmed_record"] = current
        remember({"recipe_id": current, "outcome": "failed", "reason": report["error"]})
    except KeyboardInterrupt:
        report["interrupted"] = True
        report["unconfirmed_record"] = current
    report["status"] = "complete" if report["processed"] == report["total"] and not report["conflicts"] and not report["failed"] and not report.get("interrupted") else "partial"
    report["remaining"] = report["total"] - report["processed"]
    report["resumable"] = report["status"] != "complete"
    return {**report, "results": results, "results_truncated": result_count > len(results)}


def restore_private_archive(path: Path | str, store) -> dict:
    """Restore owner-selected private history under caller in-process offline locks.

    Full staging verification precedes any destination asset or bank writes.
    Only RecipeStore owns SQL; each exact entry commits independently. A later
    failure reports prior completed outcomes, and replay compares complete
    entries instead of overwriting differences. This is never an ordinary RPC.
    """
    from recipes import RecipeStore
    if not isinstance(store, RecipeStore):
        raise RecipeError("private restore requires an explicit recipe store")
    with _staged_private_archive(path) as (archive, digest):
        return _restore_private_entries(archive, store, digest)


def export_private_archive(destination: Path | str, store) -> dict:
    """Export one coherent read-only recipe snapshot under caller offline locks.

    The exact household and supported bank schema are checked locally and never exported.
    SQLite WAL mode is rejected: a read-only SQLite connection can otherwise
    create source-side shared-memory files. No checkpoint, migration, cleanup or
    RecipeStore connection helper is used. Temporary files stay beneath the
    caller-selected output parent and are removed when this call finishes.
    """
    from recipes import RecipeStore, _stored_recipe_document
    if not isinstance(store, RecipeStore):
        raise RecipeError("private export requires an explicit recipe store")
    output = Path(destination)
    with _regular_file(store.path) as handle:
        header = handle.read(100)
        if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
            raise RecipeError("private export requires a checkpointed rollback-journal recipe bank")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(store.path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise RecipeError("private export requires an idle recipe bank")
    try:
        with tempfile.TemporaryDirectory(prefix=".private-recipes-", dir=output.parent) as temporary:
            staging = Path(temporary)
            files = {"records.jsonl": staging / "records.jsonl"}
            counts = {"recipes_count": 0, "records_count": 0}
            private_schema_version = 1
            total_bytes = 0
            asset_bytes = 0
            connection = sqlite3.connect(store.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                metadata = dict(connection.execute("SELECT key,value FROM metadata WHERE key IN ('household','schema_version')"))
                if (metadata.get("household") != store.household
                        or metadata.get("schema_version") not in {"6", "7", "8"}):
                    raise RecipeError("private export household/schema differs")
                for table, maximum in (("recipes", MAX_IMPORT_RECORDS), ("revisions", MAX_PRIVATE_RECORDS)):
                    if connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] > maximum:
                        raise RecipeError("private recipe snapshot is oversized")
                    if connection.execute(f"SELECT 1 FROM {table} WHERE typeof(document) != 'text' OR length(CAST(document AS BLOB)) > ? LIMIT 1", (MAX_RECIPE_BYTES,)).fetchone():
                        raise RecipeError("private stored recipe document is invalid or oversized")
                has_status_provenance = metadata["schema_version"] in {"7", "8"}
                deletions = ([dict(row) for row in connection.execute(
                    "SELECT * FROM pack_deletions ORDER BY entry_origin,pack_id,pack_recipe_id LIMIT ?",
                    (MAX_IMPORT_RECORDS + 1,))] if metadata["schema_version"] == "8" else [])
                tables = ("revisions", "recipe_entry_metadata", "recipe_favorites")
                if has_status_provenance:
                    tables += ("recipe_pack_status",)
                for table in tables:
                    if connection.execute(f"SELECT 1 FROM {table} t LEFT JOIN recipes r ON r.id=t.recipe_id WHERE r.id IS NULL LIMIT 1").fetchone():
                        raise RecipeError("private recipe snapshot contains orphan rows")
                if has_status_provenance and connection.execute("""
                        SELECT 1 FROM recipe_pack_status p
                        LEFT JOIN recipe_entry_metadata m ON m.recipe_id=p.recipe_id
                        WHERE m.entry_origin IS NULL OR m.entry_origin NOT IN ('bundled','collection')
                        LIMIT 1""").fetchone():
                    raise RecipeError("private pack status provenance has no pack origin")
                with files["records.jsonl"].open("xb") as records:
                    os.chmod(files["records.jsonl"], 0o600)
                    for current in connection.execute("SELECT id,revision,status,source_key,document,created_at,updated_at,created_via FROM recipes ORDER BY id"):
                        identity = current["id"]
                        origin = connection.execute("SELECT entry_origin,pack_id,pack_recipe_id,pack_version,baseline_hash FROM recipe_entry_metadata WHERE recipe_id=?", (identity,)).fetchone()
                        if origin is None:
                            raise RecipeError("private recipe origin metadata is missing")
                        if origin["entry_origin"] == "collection":
                            private_schema_version = max(private_schema_version, 2)
                        pack = None
                        if any(origin[key] is not None for key in ("pack_id", "pack_recipe_id", "pack_version", "baseline_hash")):
                            pack = {"pack_id": origin["pack_id"], "recipe_id": origin["pack_recipe_id"], "version": origin["pack_version"], "baseline_hash": origin["baseline_hash"]}
                            provenance = (connection.execute(
                                "SELECT applied_revision,local_status FROM recipe_pack_status WHERE recipe_id=?",
                                (identity,)).fetchone() if has_status_provenance else None)
                            if provenance:
                                if (type(provenance["applied_revision"]) is not int
                                        or type(provenance["local_status"]) is not int
                                        or provenance["local_status"] not in (0, 1)):
                                    raise RecipeError("private pack status provenance is invalid")
                                pack["status_provenance"] = {"applied_revision": provenance["applied_revision"],
                                                             "local_status": bool(provenance["local_status"])}
                                private_schema_version = 3
                        favorite = connection.execute("SELECT library_id,is_favorite,favorite_revision,created_at,updated_at FROM recipe_favorites WHERE recipe_id=?", (identity,)).fetchall()
                        if len(favorite) > 1 or (favorite and (favorite[0]["library_id"] != "builtin" or favorite[0]["is_favorite"] not in (0, 1))):
                            raise RecipeError("private favorite state is invalid")
                        favorite = {key: favorite[0][key] for key in ("is_favorite", "favorite_revision", "created_at", "updated_at")} if favorite else None
                        if favorite is not None:
                            favorite["is_favorite"] = bool(favorite["is_favorite"])
                        entry = _private_entry({"type": "entry", **{key: current[key] for key in ("id", "revision", "status", "source_key", "created_at", "updated_at", "created_via")}, "entry_origin": origin["entry_origin"], "pack": pack, "favorite": favorite})
                        entry_bytes = 0

                        def emit(row):
                            nonlocal entry_bytes, total_bytes
                            line = canonical_bytes(row)
                            entry_bytes += len(line) + 1
                            total_bytes += len(line) + 1
                            counts["records_count"] += 1
                            if len(line) > MAX_RECORD_BYTES or entry_bytes > MAX_PRIVATE_ENTRY_BYTES or total_bytes > MAX_RECORDS_BYTES or total_bytes + asset_bytes > MAX_EXPANDED_BYTES - MAX_MANIFEST_BYTES or counts["records_count"] > MAX_PRIVATE_RECORDS:
                                raise RecipeError("private recipe snapshot is oversized")
                            records.write(line + b"\n")

                        emit(entry)
                        last = first = None
                        for version in connection.execute("SELECT recipe_id,revision,status,document,created_at FROM revisions WHERE recipe_id=? ORDER BY revision", (identity,)):
                            # Strict JSON duplicate/nonfinite detection precedes the shared stored decoder.
                            document = _stored_recipe_document(canonical_bytes(_json(version["document"].encode("utf-8"))))
                            row = _private_revision({"type": "revision", **{key: version[key] for key in ("recipe_id", "revision", "status", "created_at")}, "document": document})
                            emit(row)
                            first = first or row
                            last = row
                            image = document.get("image")
                            if image:
                                name = f"assets/{image['asset_id'][7:]}.jpg"
                                if name not in files:
                                    if len(files) + 1 >= MAX_MEMBERS:
                                        raise RecipeError("private archive has too many historical assets")
                                    data = store.assets.read(image["asset_id"])
                                    asset_bytes += len(data)
                                    if total_bytes + asset_bytes > MAX_EXPANDED_BYTES - MAX_MANIFEST_BYTES:
                                        raise RecipeError("private recipe assets are oversized")
                                    path = staging / (image["asset_id"][7:] + ".jpg")
                                    path.write_bytes(data)
                                    os.chmod(path, 0o600)
                                    files[name] = path
                        current_document = _stored_recipe_document(canonical_bytes(_json(current["document"].encode("utf-8"))))
                        if (last is None or last["revision"] != entry["revision"] or last["status"] != entry["status"]
                                or last["document"] != current_document or last["created_at"] != entry["updated_at"]
                                or first["created_at"] != entry["created_at"]):
                            raise RecipeError("private recipe head/history differs")
                        counts["recipes_count"] += 1
            finally:
                connection.close()
            return write_private_archive(output, {"format": FORMAT, "format_version": FORMAT_VERSION,
                "kind": "private", "private_schema_version": 4 if deletions else private_schema_version,
                **({"pack_deletions": deletions} if deletions else {}), **counts}, files)
    except sqlite3.Error as exc:
        raise RecipeError("private recipe snapshot is unavailable") from exc


@contextmanager
def _verified_archive(path: Path | str, expected: Mapping):
    """Bind one opened file to a previously selected exact descriptor."""
    fields = (
        "format", "format_version", "kind", "recipe_schema_version",
        "pack_id", "pack_version", "normalizer_version",
    )
    if not isinstance(expected, Mapping) or not all(field in expected for field in (*fields, "bytes", "sha256")):
        raise RecipeError("a complete recipe pack descriptor is required")
    if expected["kind"] not in {OFFICIAL_PACK_KIND, LOCAL_PACK_KIND}:
        raise RecipeError("recipe pack descriptor kind is invalid")
    if expected["kind"] == LOCAL_PACK_KIND:
        fields += ("pack_revision",)
        if (
            type(expected.get("pack_revision")) is not int
            or not 1 <= expected["pack_revision"] <= 2**63 - 1
        ):
            raise RecipeError("collection pack descriptor revision is invalid")
    if type(expected["bytes"]) is not int or not 0 < expected["bytes"] <= MAX_ARCHIVE_BYTES or not isinstance(expected["sha256"], str) or not _DIGEST.fullmatch(expected["sha256"]):
        raise RecipeError("recipe pack descriptor size/digest is invalid")
    if type(expected["format_version"]) is not int or type(expected["recipe_schema_version"]) is not int:
        raise RecipeError("recipe pack descriptor versions are invalid")
    for field in ("pack_id", "pack_version", "normalizer_version"):
        _text(expected[field], field)
    try:
        with _regular_file(Path(path)) as handle:
            actual_size = 0
            digest = hashlib.sha256()
            while chunk := handle.read(CHUNK_BYTES):
                actual_size += len(chunk)
                if actual_size > expected["bytes"]:
                    raise RecipeError("archive differs from selected recipe pack size")
                digest.update(chunk)
            if actual_size != expected["bytes"] or digest.hexdigest() != expected["sha256"]:
                raise RecipeError("archive differs from selected recipe pack digest/size")
            _directory_bound(handle)
            with zipfile.ZipFile(handle) as zipped:
                archive = PortableArchive(zipped)
                if any(archive.manifest[field] != expected[field] for field in fields):
                    raise RecipeError("archive manifest differs from selected recipe pack descriptor")
                yield archive
    except (zipfile.BadZipFile, EOFError, UnicodeError, struct.error, NotImplementedError) as exc:
        raise RecipeError("selected recipe archive is invalid") from exc


def inspect_local_archive(
    path: Path | str, *, reserved_pack_ids: tuple[str, ...] = (),
) -> dict:
    """Read and validate one user-selected collection without granting trust.

    The returned descriptor binds subsequent staging, preflight and application
    to the exact bytes inspected here. Collection content remains untrusted and
    cannot carry service-owned review or acceptance decisions.
    """
    try:
        with _regular_file(Path(path)) as source, tempfile.TemporaryFile() as handle:
            size = 0
            digest = hashlib.sha256()
            while chunk := source.read(CHUNK_BYTES):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise RecipeError("portable archive is too large")
                digest.update(chunk)
                handle.write(chunk)
            if size == 0:
                raise RecipeError("portable archive is empty")
            handle.flush()
            _directory_bound(handle)
            with zipfile.ZipFile(handle) as zipped:
                archive = PortableArchive(zipped)
                if archive.manifest["kind"] != LOCAL_PACK_KIND:
                    raise RecipeError("local import requires a collection recipe pack")
                if archive.manifest["pack_id"] in reserved_pack_ids:
                    raise RecipeError("collection pack_id is reserved for a publisher bundle")
                checked = _preflight(archive, trust="local")
                return {
                    **{
                        field: archive.manifest[field]
                        for field in (
                            "format", "format_version", "kind", "recipe_schema_version",
                            "pack_id", "pack_version", "pack_revision", "normalizer_version",
                        )
                    },
                    "bytes": size,
                    "sha256": digest.hexdigest(),
                    "display_name": archive.manifest.get(
                        "display_name", DEFAULT_COLLECTION_DISPLAY_NAME
                    ),
                    "membership_mode": archive.manifest.get("membership_mode", "merge"),
                    "records_count": checked["records_count"],
                    "files_count": checked["files_count"],
                    "expanded_bytes": checked["expanded_bytes"],
                }
    except (zipfile.BadZipFile, EOFError, UnicodeError, struct.error, NotImplementedError) as exc:
        raise RecipeError("local recipe archive is invalid") from exc


def preflight_archive(path: Path | str, expected_descriptor: Mapping) -> dict:
    """Read-only installer preflight. A manifest cannot supply its own descriptor.

    The installer chooses expected_descriptor from the reviewed release, before
    acquiring the archive. This function is not an ordinary recipe-upload tool.
    """
    with _verified_archive(path, expected_descriptor) as archive:
        trust = "official" if archive.manifest["kind"] == OFFICIAL_PACK_KIND else "local"
        return {**_preflight(archive, trust=trust), "archive_sha256": expected_descriptor["sha256"],
                "pack_id": archive.manifest["pack_id"], "pack_version": archive.manifest["pack_version"],
                **({"pack_revision": archive.manifest["pack_revision"]}
                   if archive.manifest["kind"] == LOCAL_PACK_KIND else {}),
                "kind": archive.manifest["kind"],
                "display_name": archive.manifest.get("display_name", DEFAULT_COLLECTION_DISPLAY_NAME),
                "membership_mode": archive.manifest.get("membership_mode", "merge"),
                "recipe_schema_version": archive.manifest["recipe_schema_version"]}


def _preflight(archive: PortableArchive, *, trust: str) -> dict:
    from recipe_assets import validate_managed
    from recipe_quantities import UNITS, normalized_unit
    from recipes import evidence_inputs, normalize_recipe, recipe_evidence_fields, recipe_source_provider, scale_recipe
    for field in ("pack_id", "pack_version"):
        value = archive.manifest[field]
        if unicodedata.normalize("NFC", value).strip() != value:
            raise RecipeError("pack identity must use canonical bank text")
    archive._check_pack_budget()
    # Check each member once in this pass. Normalization is read-only.
    # Only a fully consumed, verified archive can reach installation.
    for name in archive.inventory:
        if match := _ASSET.fullmatch(name):
            validate_managed(archive._read(name), "sha256:" + match[1])
        elif name != "records.jsonl":
            for _ in archive.chunks(name):
                pass
    count = 0
    for record in archive.records():
        count += 1
        if record["recipe_id"] in archive.manifest.get("withdrawals", {}):
            raise RecipeError("a withdrawn recipe cannot also be present in the pack")
        if unicodedata.normalize("NFC", record["recipe_id"]).strip() != record["recipe_id"]:
            raise RecipeError("pack record identity must use canonical bank text")
        recipe = normalize_recipe(record["recipe"])
        if canonical_bytes(recipe) != canonical_bytes(record["recipe"]):
            raise RecipeError("pack recipe differs from its declared normalized schema")
        if recipe_source_provider(recipe) is not None:
            raise RecipeError("a recipe pack cannot contain store-bound recipes")
        if any(item.get("acceptance") for value in recipe_evidence_fields(recipe).values() for item in evidence_inputs(value)):
            raise RecipeError("a recipe pack cannot supply local estimate acceptance")
        for evidence in recipe_evidence_fields(recipe).values():
            for item in evidence_inputs(evidence):
                review = item.get("project_review")
                if review is not None and trust == "local":
                    raise RecipeError("a local collection cannot supply project review")
                if review is not None and review != {
                    "publisher": "Meal Concierge", "pack_id": archive.manifest["pack_id"],
                    "pack_version": archive.manifest["pack_version"],
                }:
                    raise RecipeError("project review does not match the verified release")
        if record["status"] == "ready":
            if any(
                item.get("scalable") is True
                and normalized_unit(item.get("unit")) not in UNITS
                for item in recipe["ingredients"]
            ):
                raise RecipeError("a ready pack recipe has unsupported shopping units")
            scaled = scale_recipe(recipe)
            if not scaled["readiness"]["scaling_ready"] or not all(item["scalable"] for item in scaled["shopping_requirements"]):
                raise RecipeError("a ready pack recipe has unresolved quantities or servings")
    return archive._verified_counts(count)


@contextmanager
def _pack_directory(state: Path, manifest: Mapping):
    """Open a state-relative metadata directory without following archive paths."""
    identity = hashlib.sha256(canonical_bytes([manifest["pack_id"], manifest["pack_version"]])).hexdigest()
    descriptors = []
    try:
        root = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root)
        for name in ("pack-metadata", identity):
            try:
                os.mkdir(name, mode=0o700, dir_fd=root)
                os.fsync(root)
            except FileExistsError:
                pass
            root = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            descriptors.append(root)
        yield root, f"pack-metadata/{identity}"
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _read_regular_at(directory: int, name: str, maximum: int | None = None) -> bytes:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (maximum is not None and info.st_size > maximum):
                raise RecipeError("retained recipe collection metadata is irregular or oversized")
            value = handle.read() if maximum is None else handle.read(maximum + 1)
            if maximum is not None and len(value) > maximum:
                raise RecipeError("retained recipe collection metadata is oversized")
            return value
    except OSError as exc:
        raise RecipeError("retained recipe collection metadata is unavailable") from exc


def _pack_metadata_inventory(state: Path, pack_id: str) -> dict[str, Any]:
    """Preflight retained manifests and collect only assets ever shipped by one pack."""
    directories = []
    empty_directories = []
    assets = set()
    descriptors = []
    try:
        root = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root)
        try:
            metadata = os.open("pack-metadata", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        except FileNotFoundError:
            return {"directories": [], "empty_directories": [], "assets": set()}
        descriptors.append(metadata)
        for name in sorted(os.listdir(metadata)):
            if name == ".DS_Store" and stat.S_ISREG(os.stat(name, dir_fd=metadata, follow_symlinks=False).st_mode):
                continue  # Finder metadata is neither a collection directory nor owned collection data.
            if not _PACK_METADATA_DIRECTORY.fullmatch(name):
                raise RecipeError(f"retained recipe collection metadata has an invalid directory: {name[:120]!r}")
            directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=metadata)
            descriptors.append(directory)
            entries = sorted(os.listdir(directory))
            if not entries:
                empty_directories.append(name)
                descriptors.pop()
                os.close(directory)
                continue
            if "manifest.json" not in entries:
                raise RecipeError("retained recipe collection metadata is missing its manifest")
            manifest = _manifest(_json(_read_regular_at(directory, "manifest.json", MAX_MANIFEST_BYTES)))
            identity = hashlib.sha256(canonical_bytes([
                manifest["pack_id"], manifest["pack_version"],
            ])).hexdigest()
            if identity != name:
                raise RecipeError("retained recipe collection metadata identity differs")
            if manifest["pack_id"] == pack_id:
                for entry in entries:
                    if entry not in _PACK_METADATA_FILES and not _PACK_METADATA_TEMPORARY.fullmatch(entry):
                        raise RecipeError("retained recipe collection metadata has an unexpected file")
                    info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT_BYTES:
                        raise RecipeError("retained recipe collection metadata is irregular or oversized")
                item = {"name": name, "manifest": manifest}
                if manifest["kind"] == LOCAL_PACK_KIND:
                    try:
                        status = _json(_read_regular_at(
                            directory, "status.json", MAX_REPORT_BYTES,
                        ))
                    except RecipeError:
                        status = None
                    digest = status.get("archive_sha256") if isinstance(status, Mapping) else None
                    if isinstance(digest, str) and _DIGEST.fullmatch(digest):
                        item["archive_sha256"] = digest
                directories.append(item)
                assets.update(
                    "sha256:" + match[1]
                    for item in manifest["files"]
                    if (match := _ASSET.fullmatch(item["path"]))
                )
            descriptors.pop()
            os.close(directory)
        return {"directories": directories, "empty_directories": empty_directories, "assets": assets}
    except OSError as exc:
        raise RecipeError("retained recipe collection metadata is unavailable") from exc
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


_COLLECTION_NAMES: dict[str, tuple[list, dict[str, str]]] = {}


def installed_collection_names(state_directory: Path | str) -> dict[str, str]:
    """Display names of installed collections, for presentation only.

    A collection whose retained manifest cannot be read is simply left out, and
    its pack_id is shown instead. Nothing here decides what may be imported.
    """
    try:
        root = os.open(Path(state_directory) / "pack-metadata", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return {}
    try:
        manifests = []
        for name in sorted(os.listdir(root))[:256]:
            if not _PACK_METADATA_DIRECTORY.fullmatch(name):
                continue
            try:
                info = os.stat(f"{name}/manifest.json", dir_fd=root, follow_symlinks=False)
            except OSError:
                continue
            manifests.append((name, info.st_mtime_ns, info.st_size))
        # Manifests list every file of a collection; read them again only when one changed.
        cached = _COLLECTION_NAMES.get(str(state_directory))
        if cached is not None and cached[0] == manifests:
            return dict(cached[1])
        newest: dict[str, tuple] = {}
        for name, modified, _size in manifests:
            try:
                directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            except OSError:
                continue
            try:
                manifest = _manifest(_json(_read_regular_at(directory, "manifest.json", MAX_MANIFEST_BYTES)))
                # Several versions can be retained; the latest revision names the collection.
                version = (manifest.get("pack_revision") or 0, modified)
                if version >= newest.get(manifest["pack_id"], ((-1, -1), ""))[0]:
                    newest[manifest["pack_id"]] = (version, manifest.get("display_name", DEFAULT_COLLECTION_DISPLAY_NAME))
            except (OSError, RecipeError, ValueError, KeyError, TypeError):
                continue
            finally:
                os.close(directory)
        names = {pack_id: label for pack_id, (_version, label) in newest.items()}
        _COLLECTION_NAMES.clear()
        _COLLECTION_NAMES[str(state_directory)] = (manifests, dict(names))
        return names
    except OSError:
        return {}
    finally:
        os.close(root)


def _validate_local_collection_update(
    state: Path, manifest: Mapping, *, existing_records: int,
) -> None:
    """Reject identity collisions, missing history and revision rollback."""
    inventory = _pack_metadata_inventory(state, manifest["pack_id"])
    if existing_records and not inventory["directories"]:
        raise RecipeError(
            "collection metadata is missing; restore it before updating this pack_id"
        )
    incoming_revision = manifest["pack_revision"]
    for item in inventory["directories"]:
        retained = item["manifest"]
        if retained["kind"] != LOCAL_PACK_KIND:
            raise RecipeError("collection pack_id collides with a publisher bundle")
        retained_revision = retained["pack_revision"]
        if retained_revision > incoming_revision:
            raise RecipeError("collection pack_revision would downgrade installed content")
        if (
            retained_revision == incoming_revision
            and canonical_bytes(retained) != canonical_bytes(manifest)
        ):
            raise RecipeError("collection pack_revision already identifies different content")


def _state_asset_references(state: Path) -> set[str]:
    """Protect asset identifiers retained by current or migration-backup state."""
    references = set()

    def collect(value: Any) -> None:
        if isinstance(value, str):
            if _ASSET_ID.fullmatch(value):
                references.add(value)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    try:
        with os.scandir(state) as entries:
            names = [entry.name for entry in entries]
        json_names = sorted(
            name for name in names if name == "state.json" or _STATE_BACKUP.fullmatch(name)
        )
        recipe_backups = sorted(name for name in names if _RECIPE_BACKUP.fullmatch(name))
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in json_names:
                collect(_json(_read_regular_at(directory, name)))
            for name in recipe_backups:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory,
                )
                with os.fdopen(descriptor, "rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        raise RecipeError("recipe bank migration backup is irregular")
                    overlap = b""
                    while chunk := handle.read(CHUNK_BYTES):
                        value = overlap + chunk
                        references.update(match.group().decode("ascii") for match in _ASSET_ID_BYTES.finditer(value))
                        overlap = value[-70:]
        finally:
            os.close(directory)
        return references
    except OSError as exc:
        raise RecipeError("household state asset references are unavailable") from exc


def _remove_pack_metadata(
    state: Path, inventory: Mapping[str, Any], pack_id: str, kind: str,
) -> dict[str, int]:
    """Delete preflighted target metadata, leaving each manifest until last."""
    deleted_directories = deleted_bytes = 0
    descriptors = []
    try:
        root = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root)
        metadata = os.open("pack-metadata", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        descriptors.append(metadata)
        for item in inventory["directories"]:
            name = item["name"]
            try:
                directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=metadata)
            except FileNotFoundError:
                continue
            descriptors.append(directory)
            entries = sorted(os.listdir(directory))
            if "manifest.json" not in entries:
                raise RecipeError("retained recipe collection metadata changed during removal")
            manifest = _manifest(_json(_read_regular_at(directory, "manifest.json", MAX_MANIFEST_BYTES)))
            identity = hashlib.sha256(canonical_bytes([
                manifest["pack_id"], manifest["pack_version"],
            ])).hexdigest()
            if (
                identity != name
                or manifest["pack_id"] != pack_id
                or manifest["kind"] != kind
            ):
                raise RecipeError("retained recipe collection metadata changed during removal")
            for entry in entries:
                if entry not in _PACK_METADATA_FILES and not _PACK_METADATA_TEMPORARY.fullmatch(entry):
                    raise RecipeError("retained recipe collection metadata changed during removal")
                info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise RecipeError("retained recipe collection metadata changed during removal")
            for entry in sorted(entries, key=lambda value: value == "manifest.json"):
                info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
                os.unlink(entry, dir_fd=directory)
                deleted_bytes += info.st_size
            os.fsync(directory)
            descriptors.pop()
            os.close(directory)
            os.rmdir(name, dir_fd=metadata)
            deleted_directories += 1
        for name in inventory["empty_directories"]:
            try:
                os.rmdir(name, dir_fd=metadata)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
        os.fsync(metadata)
        return {"deleted_directories": deleted_directories, "deleted_bytes": deleted_bytes}
    except OSError as exc:
        raise RecipeError("retained recipe collection metadata removal failed") from exc
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _report_bytes(directory: int, name: str, value: bytes, *, immutable: bool = False) -> None:
    """Retain exact notices; progress replacement never touches household journals."""
    if immutable:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != len(value) or handle.read(len(value) + 1) != value:
                    raise RecipeError("this pack version already has different retained metadata")
            return
    temporary = ".pack-" + secrets.token_hex(16)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        if immutable:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        else:
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def remove_collection(state_directory: Path | str, household: str,
                      expected_descriptor: Mapping) -> dict[str, Any]:
    """Permanently remove one installer-selected collection offline.

    Database deletion is atomic. File cleanup is deliberately resumable: the
    retained manifests remain as the authoritative cleanup inventory until all
    candidate assets and free database pages have been handled.
    """
    from recipe_assets import RecipeAssetError, RecipeAssets
    from recipes import RecipeStore

    if not isinstance(expected_descriptor, Mapping):
        raise RecipeError("a trusted recipe collection identity is required")
    kind = expected_descriptor.get("kind", OFFICIAL_PACK_KIND)
    if kind == OFFICIAL_PACK_KIND:
        entry_origin = "bundled"
    elif kind == LOCAL_PACK_KIND:
        entry_origin = "collection"
    else:
        raise RecipeError("recipe collection removal requires a bundled or local collection identity")
    pack_id = _text(expected_descriptor.get("pack_id"), "pack_id")
    if len(pack_id) > 128:
        raise RecipeError("portable pack_id exceeds the bank metadata limit")
    display_name = expected_descriptor.get("display_name", DEFAULT_COLLECTION_DISPLAY_NAME)
    _text(display_name, "display_name")
    state = Path(state_directory)
    store = RecipeStore(state / "recipes.sqlite3", household)
    assets = RecipeAssets(state / "recipe-assets")

    inventory = _pack_metadata_inventory(state, pack_id)
    if any(item["manifest"]["kind"] != kind for item in inventory["directories"]):
        raise RecipeError("recipe collection removal identity differs from retained metadata")
    if kind == LOCAL_PACK_KIND and not any(
        item.get("archive_sha256") == expected_descriptor.get("sha256")
        for item in inventory["directories"]
    ):
        raise RecipeError(
            "the selected local collection ZIP was not installed; import its exact ZIP before removal"
        )
    state_references = _state_asset_references(state)
    count = store.count_pack_records(pack_id, entry_origin=entry_origin)
    # Without the retained manifests there is no exact bounded inventory of
    # historical files shipped by this pack, so do not strand them silently.
    if count and not inventory["directories"]:
        raise RecipeError("recipe collection metadata is missing; update/import it before removal")
    store.referenced_asset_ids()  # Preflight the actual retained database schema.
    assets.preflight_removal(inventory["assets"])

    deleted = None
    try:
        deleted = store.delete_absent_pack_records(
            pack_id=pack_id,
            present_recipe_ids=(),
            entry_origin=entry_origin,
        )
        retained_references = state_references | store.referenced_asset_ids()
        candidate_assets = inventory["assets"]
        removable_assets = candidate_assets - retained_references
        asset_report = assets.remove_many(removable_assets)
        database_report = store.compact() if deleted or inventory["directories"] else {
            "before_bytes": store.path.stat().st_size,
            "after_bytes": store.path.stat().st_size,
            "reclaimed_bytes": 0,
            "free_bytes_before": 0,
            "compacted": False,
        }
        metadata_report = (
            _remove_pack_metadata(state, inventory, pack_id, kind)
            if inventory["directories"] or inventory["empty_directories"]
            else {"deleted_directories": 0, "deleted_bytes": 0}
        )
    except (OSError, RecipeError, RecipeAssetError) as exc:
        if deleted is not None:
            rerun_command = (
                "remove-recipe-pack" if kind == LOCAL_PACK_KIND
                else "remove-recipe-collection"
            )
            raise RecipeError(
                "recipe collection entries were removed, but storage cleanup is incomplete; "
                f"rerun {rerun_command}"
            ) from exc
        raise

    retained_candidates = candidate_assets & retained_references
    return {
        "status": "complete",
        "kind": kind,
        "pack_id": pack_id,
        "display_name": display_name,
        "deleted": len(deleted),
        "deleted_favorites": sum(item["was_favorite"] for item in deleted),
        "deleted_locally_modified": sum(item["locally_modified"] for item in deleted),
        "candidate_assets": len(candidate_assets),
        "deleted_assets": asset_report["deleted"],
        "missing_assets": asset_report["missing"],
        "retained_referenced_assets": len(retained_candidates),
        "deleted_metadata_directories": metadata_report["deleted_directories"],
        "database": database_report,
        "reclaimed_bytes": (
            asset_report["deleted_bytes"]
            + metadata_report["deleted_bytes"]
            + database_report["reclaimed_bytes"]
        ),
        "household_history_preserved": True,
    }


def resolve_archive_conflict(path, state_directory, household, expected_descriptor, *,
                             pack_recipe_id, expected_revision, disposition):
    """Resolve one exact record from a verified archive under offline ownership."""
    from recipes import RecipeStore
    from recipe_assets import RecipeAssets
    with _verified_archive(path, expected_descriptor) as archive:
        local = archive.manifest['kind'] == LOCAL_PACK_KIND
        _preflight(archive, trust='local' if local else 'official')
        selected = None
        for record in archive.records():
            if record['recipe_id'] == pack_recipe_id:
                if selected is not None:
                    raise RecipeError('selected pack recipe identity is duplicated')
                selected = record
        if selected is None:
            raise RecipeError('selected recipe is absent from the exact archive')
        state = Path(state_directory)
        store = RecipeStore(state / 'recipes.sqlite3', household)
        if image := selected['recipe'].get('image'):
            RecipeAssets(state / 'recipe-assets').install_managed(image['asset_id'], archive.read_asset(image['asset_id']))
        return store.resolve_pack_record_conflict(selected['recipe'], pack_id=archive.manifest['pack_id'],
            recipe_id=pack_recipe_id, version=archive.manifest['pack_version'],
            status=selected['status'], entry_origin='collection' if local else 'bundled',
            archive_sha256=expected_descriptor['sha256'], expected_revision=expected_revision,
            disposition=disposition)


def withdrawal_preview(path, state_directory, household, expected):
    """Compare one verified archive to one coherent, read-only bank snapshot."""
    rows = []
    with _verified_archive(path, expected) as archive:
        origin = "collection" if archive.manifest["kind"] == LOCAL_PACK_KIND else "bundled"
        bank = Path(state_directory) / "recipes.sqlite3"
        if archive.manifest.get("membership_mode") == AUTHORITATIVE_MEMBERSHIP and (bank.exists() or bank.is_symlink()):
            with _regular_file(bank) as handle:
                if handle.read(20)[18:20] != b"\x01\x01":
                    raise RecipeError("withdrawal preview requires a regular rollback-journal bank")
            present = {record["recipe_id"] for record in archive.records()}
            from contextlib import closing
            with closing(sqlite3.connect(bank.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                owner = db.execute("SELECT value FROM metadata WHERE key='household'").fetchone()
                if not owner or owner[0] != household:
                    raise RecipeError("withdrawal preview household differs")
                for row in db.execute("""SELECT m.pack_recipe_id AS recipe_id,r.id,r.name,r.revision,
                        r.content_hash,m.baseline_hash,coalesce(f.is_favorite,0) AS favorite,
                        coalesce(f.favorite_revision,0) AS favorite_revision
                    FROM recipe_entry_metadata m JOIN recipes r ON r.id=m.recipe_id
                    LEFT JOIN recipe_favorites f ON f.library_id='builtin' AND f.recipe_id=r.id
                    WHERE m.pack_id=? AND m.entry_origin=? ORDER BY m.pack_recipe_id""",
                        (archive.manifest["pack_id"], origin)):
                    if row["recipe_id"] not in present:
                        rows.append(dict(row))
    binding = hashlib.sha256(canonical_bytes([expected["sha256"], household, rows])).hexdigest()
    return {"review": binding, "count": len(rows), "favorites": sum(row["favorite"] for row in rows),
            "locally_modified": sum(row["content_hash"] != row["baseline_hash"] for row in rows),
            "items": [{"recipe_id": row["recipe_id"], "name": row["name"], "favorite": bool(row["favorite"]),
                       "locally_modified": row["content_hash"] != row["baseline_hash"]} for row in rows[:20]],
            "truncated": len(rows) > 20}


def apply_archive(
    path: Path | str,
    state_directory: Path | str,
    household: str,
    expected_descriptor: Mapping,
    *,
    allow_removals: bool = False,
    progress=None,
) -> dict:
    """Apply a verified pack under the caller's *in-process* offline ownership.

    The installer owns the service/state lifetime locks throughout this call.
    This internal API is not an ordinary upload tool. It never restores state
    or operation journals. An authoritative pack snapshot permanently removes
    its own absent bundled identities after every incoming record has been read.
    """
    from recipe_assets import RecipeAssetError, RecipeAssets
    from recipes import RecipeStore
    if not hasattr(RecipeStore, "import_pack_record"):
        raise RecipeError("this runtime does not support per-record pack installation")
    state = Path(state_directory)
    # The caller has initialized this exact installation while holding ownership.
    with _verified_archive(path, expected_descriptor) as archive:
        local_collection = archive.manifest["kind"] == LOCAL_PACK_KIND
        checked = _preflight(archive, trust="local" if local_collection else "official")
        if (
            local_collection
            and archive.manifest.get("membership_mode", "merge") == AUTHORITATIVE_MEMBERSHIP
            and not allow_removals
        ):
            raise RecipeError(
                "authoritative local collection import requires explicit removal authorization"
            )
        store = RecipeStore(state / "recipes.sqlite3", household)
        entry_origin = "collection" if local_collection else "bundled"
        if local_collection:
            _validate_local_collection_update(
                state,
                archive.manifest,
                existing_records=store.count_pack_records(
                    archive.manifest["pack_id"], entry_origin=entry_origin,
                ),
            )
        with _pack_directory(state, archive.manifest) as (directory, relative):
            for name in ("manifest.json", "attribution.json", "coverage.json"):
                if name in archive.entries:
                    _report_bytes(directory, name, archive._read(name), immutable=True)
            assets = RecipeAssets(state / "recipe-assets")
            report = {"status": "in_progress", "archive_sha256": expected_descriptor["sha256"],
                      "pack_id": archive.manifest["pack_id"], "pack_version": archive.manifest["pack_version"],
                      **({"pack_revision": archive.manifest["pack_revision"]}
                         if local_collection else {}),
                      "kind": archive.manifest["kind"],
                      "display_name": archive.manifest.get("display_name", DEFAULT_COLLECTION_DISPLAY_NAME),
                      "membership_mode": archive.manifest.get("membership_mode", "merge"),
                      "total": checked["records_count"], "processed": 0, "created": 0,
                      "updated": 0, "unchanged": 0, "kept_deleted": 0, "deleted": 0,
                      "deleted_favorites": 0, "deleted_locally_modified": 0,
                      "conflicts": 0, "failed": 0,
                      "report_directory": relative}
            results = []
            _report_bytes(directory, "status.json", canonical_bytes(report))
            current = None
            present_recipe_ids = set()
            installed_assets = set()
            if progress is not None:
                progress(0, report['total'])
            try:
                for record in archive.records():
                    current = record["recipe_id"]
                    present_recipe_ids.add(current)
                    image = record["recipe"].get("image")
                    if image and image["asset_id"] not in installed_assets:
                        assets.install_managed(image["asset_id"], archive.read_asset(image["asset_id"]))
                        installed_assets.add(image["asset_id"])
                    outcome = store.import_pack_record(record["recipe"], pack_id=archive.manifest["pack_id"],
                        recipe_id=current, version=archive.manifest["pack_version"],
                        status=record["status"], entry_origin=entry_origin,
                        archive_sha256=expected_descriptor['sha256'])
                    category = {"created": "created", "updated": "updated", "unchanged": "unchanged", "conflict": "conflicts", "kept_deleted": "kept_deleted"}[outcome["outcome"]]
                    report[category] += 1
                    report["processed"] += 1
                    result = {"recipe_id": current, "outcome": outcome["outcome"]}
                    if outcome["outcome"] == "kept_deleted":
                        result.update(deletion_id=outcome["deletion_id"], source_matches=outcome["source_matches"])
                    else:
                        result["bank_recipe_ref"] = outcome["recipe"]["library_recipe_ref"]
                    if outcome.get("reason"):
                        result["reason"] = outcome["reason"]
                    if outcome.get('resolution'):
                        result['resolution'] = outcome['resolution']
                    results.append(result)
                    current = None
                    _report_bytes(directory, "status.json", canonical_bytes(report))
                    if progress is not None:
                        progress(report['processed'], report['total'])
                if report["membership_mode"] == AUTHORITATIVE_MEMBERSHIP:
                    deleted = store.delete_absent_pack_records(
                        pack_id=archive.manifest["pack_id"],
                        present_recipe_ids=present_recipe_ids,
                        entry_origin=entry_origin,
                    )
                    report["deleted"] = len(deleted)
                    report["deleted_favorites"] = sum(item["was_favorite"] for item in deleted)
                    report["deleted_locally_modified"] = sum(item["locally_modified"] for item in deleted)
                    results.extend({"recipe_id": item["recipe_id"], "outcome": "deleted",
                                    "name": item["name"],
                                    "bank_recipe_id": item["bank_recipe_id"],
                                    "was_favorite": item["was_favorite"],
                                    "locally_modified": item["locally_modified"],
                                    "withdrawal": archive.manifest.get("withdrawals", {}).get(item["recipe_id"], {"category": "unspecified", "reason": "Not included in this collection version; publisher supplied no reason."})}
                                   for item in deleted)
                    report["withdrawals"] = [{"recipe_id": item["recipe_id"], "name": item["name"],
                                              "was_favorite": item["was_favorite"],
                                              **archive.manifest.get("withdrawals", {}).get(item["recipe_id"], {"category": "unspecified", "reason": "Not included in this collection version; publisher supplied no reason."})} for item in deleted[:20]]
                    report["withdrawals_truncated"] = len(deleted) > 20
                    _report_bytes(directory, "status.json", canonical_bytes(report))
            except (RecipeError, RecipeAssetError) as exc:
                report["failed"] += 1
                report["error"] = str(exc)[:500]
                results.append({"recipe_id": current, "outcome": "failed", "reason": report["error"]})
            except KeyboardInterrupt:
                report["interrupted"] = True
                report["unconfirmed_record"] = current
            report["status"] = "complete" if report["processed"] == report["total"] and not report["conflicts"] and not report["failed"] and not report.get("interrupted") else "partial"
            report["remaining"] = report["total"] - report["processed"]
            report["resumable"] = report["status"] != "complete"
            # Full per-record results stay in the private state, not an RPC frame.
            _report_bytes(directory, "results.json", canonical_bytes(results))
            _report_bytes(directory, "status.json", canonical_bytes(report))
            return {**report, "results": results[:100], "results_truncated": len(results) > 100}


def main() -> None:
    """Read-only CLI; the installer invokes apply_archive while owning its locks."""
    import argparse
    from recipe_assets import RecipeAssetError
    parser = argparse.ArgumentParser(description="Preflight the code-selected recipe collection")
    parser.add_argument("action", choices=("preflight",))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--expected-json", required=True)
    args = parser.parse_args()
    try:
        result = preflight_archive(args.archive, _json(args.expected_json.encode()))
    except (RecipeError, RecipeAssetError, OSError):
        print(json.dumps({"status": "invalid", "error": "recipe pack preflight failed"}))
        raise SystemExit(1)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

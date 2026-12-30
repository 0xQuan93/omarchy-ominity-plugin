"""Portable, verify-first Ominity archives.

The ZIP format contains ``manifest.json`` and only the paths enumerated by its
versioned integrity-checked manifest. Full archives are self-contained;
incremental archives cryptographically bind a parent archive and carry only
new, replaced, or removed members. An ordinary export never includes the
installation identity or mutable active Machine Era state.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

from experience import (_unique_pairs, _valid_date, _valid_era_id,
                        canonical_json, envelope, valid_signature, verify_envelope)
from journal import _journal_lock, _validate_payload as validate_journal_payload
from png_witness import png_dimensions

# Ominity archives contain a few small records plus two artifacts per Daily Om.
# Keep the restore envelope useful for years of history without accepting
# generic ZIP64-scale workloads from an untrusted import.
MAX_MEMBERS = 5_000
MAX_TOTAL_BYTES = 512 * 1024**2
MAX_ARTIFACT_BYTES = 16 * 1024**2
MAX_JSON_BYTES = 1024**2
MAX_MANIFEST_BYTES = 2 * 1024**2
CHUNK = 1024**2
HEX = re.compile(r"[0-9a-f]{64}\Z")
DAY_PATH = re.compile(r"(history|journal)/([0-9]{4})/([0-9]{4}-[0-9]{2}-[0-9]{2})\.json\Z")
ART_PATH = re.compile(r"artifacts/sha256/([0-9a-f]{2})/([0-9a-f]{64})\.(svg|png)\Z")
ERA_PATH = re.compile(r"machine-eras/([0-9a-f-]{36})\.json\Z")


class ArchiveConflict(ValueError):
    """Import would replace a canonical or content-addressed local file."""

    def __init__(self, paths: list[str]):
        self.paths = paths
        super().__init__("Archive conflicts with local immutable records: " + ", ".join(paths[:10]))


def _kind(path: str) -> tuple[str, str | None]:
    if not isinstance(path, str) or not path.isascii() or "\\" in path or "\0" in path:
        raise ValueError("Invalid archive member path")
    if (not path or path.startswith("/") or any(segment in ("", ".", "..") for segment in path.split("/"))):
        raise ValueError("Unsafe archive member path")
    match = DAY_PATH.fullmatch(path)
    if match:
        kind, year, day = match.groups()
        if not _valid_date(day) or day[:4] != year:
            raise ValueError("Invalid archive day path")
        return kind, day
    match = ART_PATH.fullmatch(path)
    if match:
        prefix, digest, suffix = match.groups()
        if prefix != digest[:2]:
            raise ValueError("Invalid content-addressed artifact path")
        return "artifact-" + suffix, digest
    match = ERA_PATH.fullmatch(path)
    if match and _valid_era_id(match.group(1)):
        return "machine-era", match.group(1)
    raise ValueError(f"Unexpected Ominity archive path: {path}")


def _media_type(path: str) -> str:
    kind, _ = _kind(path)
    return {"artifact-svg": "image/svg+xml", "artifact-png": "image/png"}.get(kind, "application/json")


def _limit(path: str) -> int:
    return MAX_ARTIFACT_BYTES if _kind(path)[0].startswith("artifact-") else MAX_JSON_BYTES


def _read_json(data: bytes) -> dict:
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)


@lru_cache(maxsize=1)
def _card_ids() -> frozenset[str]:
    raw = _read_json((Path(__file__).resolve().parent / "deck/deck.json").read_bytes())
    cards = raw["cards"] if isinstance(raw, dict) else raw
    ids = frozenset(card["id"] for card in cards)
    if len(cards) != 78 or len(ids) != 78:
        raise ValueError("Ominity deck must contain 78 unique cards")
    return ids


def _validate_record(path: str, data: bytes) -> dict | None:
    kind, key = _kind(path)
    if len(data) > _limit(path):
        raise ValueError(f"Archive member too large: {path}")
    if kind.startswith("artifact-"):
        if hashlib.sha256(data).hexdigest() != key:
            raise ValueError(f"Artifact path digest mismatch: {path}")
        if kind == "artifact-png":
            png_dimensions(data)
        if kind == "artifact-svg" and b"<svg" not in data[:4096]:
            raise ValueError(f"Invalid SVG master: {path}")
        return None
    record_type = {"history": "daily-om", "journal": "journal", "machine-era": "machine-era"}[kind]
    payload = verify_envelope(_read_json(data), record_type)
    if kind == "history":
        if (payload.get("day") != key or not isinstance(payload.get("id"), str)
                or payload["id"] not in _card_ids() or type(payload.get("reversed")) is not bool):
            raise ValueError(f"Invalid Daily Om payload: {path}")
    elif kind == "journal":
        validate_journal_payload(payload, key)
    else:
        if (payload.get("id") != key or not _valid_date(payload.get("started"))
                or (payload.get("ended") is not None and not _valid_date(payload["ended"]))
                or not valid_signature(payload.get("classes"))):
            raise ValueError(f"Invalid Machine Era payload: {path}")
    return payload


def _reference_map(records: dict[str, dict], members: dict[str, dict],
                   png_sizes: dict[str, tuple[int, int]]) -> dict[str, int]:
    """Prove that every witnessed Daily Om resolves to two assets and an era."""
    counts = {"days": 0, "legacyDays": 0, "journals": 0, "eras": 0}
    for path, payload in records.items():
        kind, _ = _kind(path)
        if kind == "journal":
            counts["journals"] += 1
        elif kind == "machine-era":
            counts["eras"] += 1
        elif kind == "history":
            counts["days"] += 1
            if payload.get("archiveOrigin") == "legacy-reading":
                legacy_machine = payload.get("machine")
                if payload.get("artwork") or (isinstance(legacy_machine, dict) and legacy_machine.get("eraId")):
                    raise ValueError("Legacy reading claims partial artwork or Machine Era provenance")
                counts["legacyDays"] += 1
                continue
            machine = payload.get("machine")
            artwork = payload.get("artwork")
            if not isinstance(machine, dict) or not isinstance(artwork, dict):
                raise ValueError(f"Daily Om lacks artwork or Machine Era: {path}")
            era_id = machine.get("eraId")
            era_path = f"machine-eras/{era_id}.json"
            if not _valid_era_id(era_id) or era_path not in records:
                raise ValueError(f"Daily Om references unavailable Machine Era: {path}")
            for field, media in (("master", "image/svg+xml"), ("visualWitness", "image/png")):
                ref = artwork.get(field)
                if not isinstance(ref, dict):
                    raise ValueError(f"Daily Om lacks {field}: {path}")
                target, digest = ref.get("relativePath"), ref.get("sha256")
                if not isinstance(target, str) or not isinstance(digest, str):
                    raise ValueError(f"Malformed artwork reference: {path}")
                target_kind, target_digest = _kind(target)
                if (target_kind != ("artifact-svg" if field == "master" else "artifact-png")
                        or target_digest != digest or ref.get("format") != media
                        or target not in members or members[target]["sha256"] != digest
                        or ref.get("bytes") != members[target]["bytes"]):
                    raise ValueError(f"Daily Om references unavailable artwork: {path}")
                if field == "visualWitness" and (
                        type(ref.get("width")) is not int or type(ref.get("height")) is not int
                        or (ref["width"], ref["height"]) != png_sizes.get(target)
                        or ref.get("aspectRatio") != "7:12"):
                    raise ValueError(f"Daily Om references mismatched PNG witness: {path}")
    return counts


def _mutable_path(path: str) -> bool:
    return _kind(path)[0] in {"journal", "machine-era"}


def _manifest(members: list[dict], *, mode: str = "full", base: dict | None = None,
              removed_paths: list[str] | None = None) -> dict:
    return envelope("archive-manifest", {
        "archiveId": str(uuid.uuid7()) if hasattr(uuid, "uuid7") else _uuid7(),
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "mode": mode,
        "base": base,
        "removedPaths": list(removed_paths or []),
        "members": members,
    })


def _uuid7() -> str:
    # Reuse the protocol's UUIDv7 generator without depending on Python 3.14.
    from experience import _era_id
    return _era_id()


def _validate_removed_paths(removed: object, member_paths: set[str]) -> list[str]:
    if not isinstance(removed, list):
        raise ValueError("Archive removedPaths must be a list")
    paths = []
    for path in removed:
        _kind(path)
        paths.append(path)
    if paths != sorted(set(paths)):
        raise ValueError("Archive removedPaths must be unique and sorted")
    if member_paths.intersection(paths):
        raise ValueError("Archive path cannot be both removed and added")
    return paths


def _validate_manifest(document: dict) -> tuple[dict, dict[str, dict], str]:
    payload = verify_envelope(document, "archive-manifest")
    digest = document["integrity"]["digest"]
    if (set(payload) != {"archiveId", "createdAt", "mode", "base", "removedPaths", "members"}
            or not _valid_era_id(payload["archiveId"])
            or not isinstance(payload["createdAt"], str)
            or not payload["createdAt"].endswith("Z")
            or not isinstance(digest, str) or not HEX.fullmatch(digest)):
        raise ValueError("Invalid Ominity archive manifest")
    try:
        datetime.fromisoformat(payload["createdAt"].replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid archive creation time") from error
    mode = payload["mode"]
    base = payload["base"]
    if mode == "full":
        if base is not None:
            raise ValueError("Full Ominity archives must not declare a base")
    elif mode == "incremental":
        if (not isinstance(base, dict) or set(base) != {"archiveId", "digest"}
                or not _valid_era_id(base["archiveId"])
                or not isinstance(base["digest"], str) or not HEX.fullmatch(base["digest"])):
            raise ValueError("Invalid incremental archive base")
    else:
        raise ValueError("Unsupported Ominity archive mode")
    entries = payload["members"]
    if not isinstance(entries, list) or len(entries) > MAX_MEMBERS:
        raise ValueError("Archive member count exceeds limit")
    paths = []
    members = {}
    total = 0
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "mediaType", "bytes", "sha256"}:
            raise ValueError("Invalid archive manifest member")
        path = entry["path"]
        _kind(path)
        member_digest = entry["sha256"]
        size = entry["bytes"]
        if (entry["mediaType"] != _media_type(path) or not isinstance(member_digest, str)
                or not HEX.fullmatch(member_digest) or type(size) is not int or size < 0
                or size > _limit(path)):
            raise ValueError(f"Invalid archive member metadata: {path}")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise ValueError("Archive total size exceeds limit")
        paths.append(path)
        members[path] = entry
    if paths != sorted(set(paths)):
        raise ValueError("Archive member paths must be unique and sorted")
    removed = _validate_removed_paths(payload["removedPaths"], set(paths))
    if mode == "full" and removed:
        raise ValueError("Full Ominity archives must not declare removals")
    if mode == "incremental" and not members and not removed:
        raise ValueError("Incremental Ominity archive has no changes")
    payload = dict(payload)
    payload["removedPaths"] = removed
    return payload, members, digest


def _safe_source(root: Path, path: str) -> Path:
    _kind(path)
    target = root
    for segment in path.split("/"):
        target = target / segment
        if target.is_symlink():
            raise ValueError(f"Symlink in Ominity archive source or destination: {path}")
    return target


def _source_metadata(root: Path, path: str) -> tuple[dict, dict | None, tuple[int, int] | None]:
    target = _safe_source(root, path)
    if not target.is_file():
        raise ValueError(f"Missing archive source: {path}")
    if target.stat().st_size > _limit(path):
        raise ValueError(f"Archive member too large: {path}")
    digest = hashlib.sha256()
    size = 0
    header = b""
    with target.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            size += len(chunk)
            if size > _limit(path):
                raise ValueError(f"Archive member too large: {path}")
            if len(header) < 4096:
                header += chunk[:4096 - len(header)]
            digest.update(chunk)
    kind, key = _kind(path)
    if kind.startswith("artifact-"):
        if digest.hexdigest() != key:
            raise ValueError(f"Artifact path digest mismatch: {path}")
        dimensions = png_dimensions(target.read_bytes()) if kind == "artifact-png" else None
        if kind == "artifact-svg" and b"<svg" not in header:
            raise ValueError(f"Invalid SVG master: {path}")
        payload = None
    else:
        payload = _validate_record(path, target.read_bytes())
        dimensions = None
    return {"path": path, "mediaType": _media_type(path), "bytes": size,
            "sha256": digest.hexdigest()}, payload, dimensions


def _collect_source(state_root: Path) -> tuple[dict[str, dict], dict[str, int]]:
    root = Path(state_root)
    members = {}
    records = {}
    png_sizes = {}
    for subdir, pattern in (("history", "*/*.json"), ("journal", "*/*.json"),
                            ("machine-eras", "*.json")):
        folder = root / subdir
        if folder.is_symlink():
            raise ValueError("Symlink in Ominity archive source")
        if folder.exists():
            for target in folder.glob(pattern):
                path = target.relative_to(root).as_posix()
                members[path], records[path], _ = _source_metadata(root, path)
    for path, payload in list(records.items()):
        if _kind(path)[0] != "history" or payload.get("archiveOrigin") == "legacy-reading":
            continue
        artwork = payload.get("artwork", {})
        for ref in (artwork.get("master"), artwork.get("visualWitness")):
            if not isinstance(ref, dict) or not isinstance(ref.get("relativePath"), str):
                raise ValueError(f"Incomplete artwork reference: {path}")
            target = ref["relativePath"]
            if target not in members:
                members[target], _, dimensions = _source_metadata(root, target)
                if dimensions is not None:
                    png_sizes[target] = dimensions
    if len(members) > MAX_MEMBERS or sum(member["bytes"] for member in members.values()) > MAX_TOTAL_BYTES:
        raise ValueError("Ominity archive exceeds resource limits")
    counts = _reference_map(records, members, png_sizes)
    return members, counts


def _diff_from_parent(current: dict[str, dict], parent: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """Compute the incremental members and removals from a verified parent map."""
    members = []
    for path in sorted(current):
        entry = current[path]
        prior = parent.get(path)
        if prior is not None and prior["sha256"] == entry["sha256"] and prior["bytes"] == entry["bytes"]:
            continue
        if prior is not None and not _mutable_path(path):
            raise ValueError(f"Local immutable record diverges from base archive: {path}")
        members.append(entry)
    removed = []
    for path in sorted(parent):
        if path in current:
            continue
        if not _mutable_path(path):
            raise ValueError(f"Local state is missing immutable path from base: {path}")
        removed.append(path)
    if not members and not removed:
        raise ValueError("No changes since the base archive")
    return members, removed


def export_archive(state_root: Path, output_path: Path, *, overwrite: bool = False,
                   base_chain: list[Path] | None = None) -> dict:
    """Write a portable ZIP without replacing an existing backup by default.

    ``base_chain`` is ordered from a full archive through any intermediate
    incrementals to the immediate parent. Omit it for a self-contained full
    export.
    """
    root = Path(state_root)
    output = Path(output_path)
    if output.is_symlink() or (output.exists() and not overwrite):
        raise FileExistsError(f"Ominity archive output already exists: {output}")
    source_members, counts = _collect_source(root)
    if not counts["days"]:
        raise ValueError("No Daily Oms are available to export")
    chain = [Path(path) for path in (base_chain or [])]
    if chain:
        output_key = output.resolve()
        for parent in chain:
            if parent.resolve() == output_key:
                raise ValueError("Incremental archive output must not overwrite a parent archive")
        parent_payload, parent_members, parent_digest, _records = _resolve_chain(chain)
        members, removed = _diff_from_parent(source_members, parent_members)
        document = _manifest(
            members,
            mode="incremental",
            base={"archiveId": parent_payload["archiveId"], "digest": parent_digest},
            removed_paths=removed,
        )
        mode = "incremental"
    else:
        members = [source_members[path] for path in sorted(source_members)]
        document = _manifest(members)
        mode = "full"
    _validate_manifest(document)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ominity-archive-", suffix=".zip", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6,
                                 allowZip64=True) as archive:
                archive.writestr("manifest.json", canonical_json(document) + b"\n")
                for member in members:
                    digest = hashlib.sha256()
                    count = 0
                    with _safe_source(root, member["path"]).open("rb") as source, archive.open(member["path"], "w") as dest:
                        while chunk := source.read(CHUNK):
                            count += len(chunk)
                            if count > member["bytes"]:
                                raise ValueError(f"Source changed during export: {member['path']}")
                            digest.update(chunk)
                            dest.write(chunk)
                    if count != member["bytes"] or digest.hexdigest() != member["sha256"]:
                        raise ValueError(f"Source changed during export: {member['path']}")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        if overwrite:
            os.replace(temporary, output)
        else:
            os.link(temporary, output)
            os.unlink(temporary)
        directory_fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {"archiveId": document["record"]["payload"]["archiveId"], "path": str(output),
            "mode": mode, "members": len(members),
            "removedPaths": len(document["record"]["payload"]["removedPaths"]), **counts}


def _zip_members(archive: zipfile.ZipFile) -> tuple[dict, dict[str, dict], str]:
    infos = archive.infolist()
    if len(infos) > MAX_MEMBERS + 1 or len({info.filename for info in infos}) != len(infos):
        raise ValueError("Archive has too many or duplicate ZIP entries")
    if not infos or sum(info.filename == "manifest.json" for info in infos) != 1:
        raise ValueError("Archive manifest is missing")
    for info in infos:
        if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError("Archive contains a directory or symlink")
        if info.filename != "manifest.json":
            _kind(info.filename)
    manifest_info = archive.getinfo("manifest.json")
    if manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise ValueError("Archive manifest exceeds size limit")
    document = _read_json(archive.read(manifest_info))
    payload, members, digest = _validate_manifest(document)
    if set(info.filename for info in infos) != set(members) | {"manifest.json"}:
        raise ValueError("ZIP entries differ from the verified manifest")
    for info in infos:
        if info.filename in members and info.file_size != members[info.filename]["bytes"]:
            raise ValueError(f"ZIP size differs from manifest: {info.filename}")
    return payload, members, digest


def _extract_archive_members(archive_path: Path, staged: Path,
                             expanded_total: int = 0) -> tuple[dict, dict[str, dict], str, int]:
    """Extract and digest-check one archive's declared members into ``staged``."""
    with zipfile.ZipFile(archive_path, "r") as archive:
        payload, members, digest = _zip_members(archive)
        for path, entry in members.items():
            target = staged / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if target.exists():
                os.unlink(target)
            with archive.open(path) as source, target.open("xb") as output:
                os.chmod(target, 0o600)
                count, member_digest, expanded_total = _copy_verified_member(
                    source, output, path, entry, expanded_total)
                output.flush()
                os.fsync(output.fileno())
            if count != entry["bytes"] or member_digest != entry["sha256"]:
                raise ValueError(f"Archive member digest or size mismatch: {path}")
            _validate_record(path, target.read_bytes())
        return payload, members, digest, expanded_total


def _load_effective_records(members: dict[str, dict], files: dict[str, Path]) -> tuple[dict[str, dict], dict[str, tuple[int, int]]]:
    records = {}
    png_sizes = {}
    for path, entry in members.items():
        target = files[path]
        contents = target.read_bytes()
        if len(contents) != entry["bytes"] or hashlib.sha256(contents).hexdigest() != entry["sha256"]:
            raise ValueError(f"Effective archive member digest or size mismatch: {path}")
        payload = _validate_record(path, contents)
        if payload is not None:
            records[path] = payload
        elif _kind(path)[0] == "artifact-png":
            png_sizes[path] = png_dimensions(contents)
    return records, png_sizes


def _apply_incremental(effective: dict[str, dict], files: dict[str, Path],
                       payload: dict, delta_members: dict[str, dict],
                       staged: Path) -> None:
    """Apply one verified incremental delta onto the effective member map."""
    for path in payload["removedPaths"]:
        if path not in effective:
            raise ValueError(f"Removal names missing path: {path}")
        if path in delta_members:
            raise ValueError(f"Archive path cannot be both removed and added: {path}")
        if not _mutable_path(path):
            raise ValueError(f"Cannot remove immutable archive path: {path}")
        del effective[path]
        files.pop(path, None)
    for path, entry in delta_members.items():
        prior = effective.get(path)
        if prior is not None:
            if prior["sha256"] == entry["sha256"] and prior["bytes"] == entry["bytes"]:
                effective[path] = entry
                files[path] = staged / path
                continue
            if not _mutable_path(path):
                raise ValueError(f"Incremental archive conflicts with immutable path: {path}")
        effective[path] = entry
        files[path] = staged / path


def _resolve_chain(paths: list[Path]) -> tuple[dict, dict[str, dict], str, dict[str, dict]]:
    """Verify a full→…→tip chain and return the tip payload plus effective map."""
    if not paths:
        raise ValueError("Archive chain is empty")
    with tempfile.TemporaryDirectory(prefix="ominity-chain-") as directory:
        root = Path(directory)
        effective: dict[str, dict] = {}
        files: dict[str, Path] = {}
        expanded_total = 0
        tip_payload = None
        tip_digest = None
        for index, archive_path in enumerate(paths):
            staged = root / f"step-{index}"
            staged.mkdir(mode=0o700)
            payload, members, digest, expanded_total = _extract_archive_members(
                Path(archive_path), staged, expanded_total)
            if index == 0:
                if payload["mode"] != "full":
                    raise ValueError("Archive chain must begin with a full archive")
                effective = dict(members)
                files = {path: staged / path for path in members}
            else:
                if payload["mode"] != "incremental":
                    raise ValueError("Archive chain continuation must be incremental")
                if (payload["base"]["archiveId"] != tip_payload["archiveId"]
                        or payload["base"]["digest"] != tip_digest):
                    raise ValueError("Incremental archive base does not match the supplied parent")
                _apply_incremental(effective, files, payload, members, staged)
            tip_payload = payload
            tip_digest = digest
            if sum(entry["bytes"] for entry in effective.values()) > MAX_TOTAL_BYTES:
                raise ValueError("Resolved archive total exceeds limit")
            if len(effective) > MAX_MEMBERS:
                raise ValueError("Resolved archive member count exceeds limit")
        records, png_sizes = _load_effective_records(effective, files)
        counts = _reference_map(records, effective, png_sizes)
        # Return copies that outlive the temporary staging directory metadata;
        # callers that need bytes must re-extract through verify/import helpers.
        return tip_payload, dict(effective), tip_digest, counts


def _extract_verified(archive_path: Path, staged: Path,
                      base_chain: list[Path] | None = None) -> tuple[dict, dict[str, dict], dict[str, int], dict[str, Path]]:
    """Resolve ``base_chain + [archive_path]`` into an effective verified member set."""
    chain = [Path(path) for path in (base_chain or [])] + [Path(archive_path)]
    if len(chain) == 1:
        payload, members, _digest, _total = _extract_archive_members(chain[0], staged)
        if payload["mode"] != "full":
            raise ValueError("Incremental Ominity archives require their verified parent chain")
        files = {path: staged / path for path in members}
        records, png_sizes = _load_effective_records(members, files)
        counts = _reference_map(records, members, png_sizes)
        return payload, members, counts, files

    with tempfile.TemporaryDirectory(prefix="ominity-chain-", dir=staged) as directory:
        # Materialize the resolved chain into ``staged`` so import can publish it.
        root = Path(directory)
        effective: dict[str, dict] = {}
        files: dict[str, Path] = {}
        expanded_total = 0
        tip_payload = None
        tip_digest = None
        for index, item in enumerate(chain):
            step = root / f"step-{index}"
            step.mkdir(mode=0o700)
            payload, members, digest, expanded_total = _extract_archive_members(
                item, step, expanded_total)
            if index == 0:
                if payload["mode"] != "full":
                    raise ValueError("Archive chain must begin with a full archive")
                effective = dict(members)
                for path in members:
                    target = staged / path
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if target.exists():
                        os.unlink(target)
                    os.link(step / path, target)
                    files[path] = target
            else:
                if payload["mode"] != "incremental":
                    raise ValueError("Archive chain continuation must be incremental")
                if (payload["base"]["archiveId"] != tip_payload["archiveId"]
                        or payload["base"]["digest"] != tip_digest):
                    raise ValueError("Incremental archive base does not match the supplied parent")
                for path in payload["removedPaths"]:
                    if path not in effective:
                        raise ValueError(f"Removal names missing path: {path}")
                    if path in members:
                        raise ValueError(f"Archive path cannot be both removed and added: {path}")
                    if not _mutable_path(path):
                        raise ValueError(f"Cannot remove immutable archive path: {path}")
                    del effective[path]
                    previous = files.pop(path, None)
                    if previous is not None and previous.exists() and previous.parent == staged / Path(path).parent:
                        # Keep staged publish set aligned with the effective map.
                        try:
                            os.unlink(previous)
                        except FileNotFoundError:
                            pass
                for path, entry in members.items():
                    prior = effective.get(path)
                    if (prior is not None and not _mutable_path(path)
                            and (prior["sha256"] != entry["sha256"] or prior["bytes"] != entry["bytes"])):
                        raise ValueError(f"Incremental archive conflicts with immutable path: {path}")
                    effective[path] = entry
                    target = staged / path
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if target.exists():
                        os.unlink(target)
                    os.link(step / path, target)
                    files[path] = target
            tip_payload = payload
            tip_digest = digest
        if sum(entry["bytes"] for entry in effective.values()) > MAX_TOTAL_BYTES:
            raise ValueError("Resolved archive total exceeds limit")
        if len(effective) > MAX_MEMBERS:
            raise ValueError("Resolved archive member count exceeds limit")
        records, png_sizes = _load_effective_records(effective, files)
        counts = _reference_map(records, effective, png_sizes)
        return tip_payload, effective, counts, files


def _copy_verified_member(source, output, path: str, entry: dict,
                          expanded_total: int) -> tuple[int, str, int]:
    """Copy one ZIP member while independently enforcing expanded-byte limits."""
    digest = hashlib.sha256()
    count = 0
    member_limit = _limit(path)
    while chunk := source.read(CHUNK):
        next_count = count + len(chunk)
        next_total = expanded_total + len(chunk)
        if next_count > member_limit:
            raise ValueError(f"Expanded archive member exceeds limit: {path}")
        if next_count > entry["bytes"]:
            raise ValueError(f"Expanded archive member exceeds declared size: {path}")
        if next_total > MAX_TOTAL_BYTES:
            raise ValueError("Expanded archive total exceeds limit")
        digest.update(chunk)
        output.write(chunk)
        count = next_count
        expanded_total = next_total
    return count, digest.hexdigest(), expanded_total


def verify_archive(archive_path: Path, *, base_chain: list[Path] | None = None) -> dict:
    """Verify every member and all historical references without importing.

    For an incremental tip, pass ``base_chain`` ordered from the full root
    through each intermediate parent.
    """
    with tempfile.TemporaryDirectory(prefix="ominity-verify-") as directory:
        payload, members, counts, _files = _extract_verified(
            Path(archive_path), Path(directory), base_chain=base_chain)
    return {"archiveId": payload["archiveId"], "mode": payload["mode"],
            "members": len(members), "removedPaths": len(payload.get("removedPaths") or []),
            **counts}


@contextmanager
def _import_lock(root: Path):
    locks = root / "locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    if locks.is_symlink():
        raise ValueError("Invalid Ominity lock directory")
    fd = os.open(locks / "archive.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o777 != 0o600:
            raise ValueError("Ominity archive lock must have mode 0600")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _digest_file(path: Path, limit: int) -> str:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            size += len(chunk)
            if size > limit:
                raise ValueError("Existing Ominity file exceeds archive limit")
            digest.update(chunk)
    return digest.hexdigest()


def _publish_new(source: Path, target: Path) -> bool:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("Invalid Ominity import destination")
    os.chmod(target.parent, 0o700)
    try:
        os.link(source, target)
    except FileExistsError:
        return False
    _fsync_dir(target.parent)
    return True


def import_archive(archive_path: Path, state_root: Path, *, journal_policy: str = "keep",
                   base_chain: list[Path] | None = None) -> dict:
    """Verify all bytes first, then publish without replacing immutable history.

    ``journal_policy='keep'`` preserves edited local reflections. ``'replace'``
    first backs them up under archive-conflicts/<archiveId>/local/. Incremental
    tips require ``base_chain`` ordered from the full root through each parent.
    """
    if journal_policy not in {"keep", "replace"}:
        raise ValueError("journal_policy must be 'keep' or 'replace'")
    root = Path(state_root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("Invalid Ominity state directory")
    os.chmod(root, 0o700)
    staging_root = root / "staging"
    staging_root.mkdir(mode=0o700, exist_ok=True)
    if staging_root.is_symlink():
        raise ValueError("Invalid Ominity staging directory")
    os.chmod(staging_root, 0o700)
    with tempfile.TemporaryDirectory(prefix="archive-", dir=staging_root) as directory:
        staged = Path(directory)
        payload, members, counts, files = _extract_verified(
            Path(archive_path), staged, base_chain=base_chain)
        parent_members = None
        if base_chain:
            _parent_payload, parent_members, _parent_digest, _parent_counts = _resolve_chain(
                [Path(path) for path in base_chain])
        conflicts = []
        journal_conflicts = []
        with _import_lock(root):
            for path in members:
                target = _safe_source(root, path)
                if not target.exists():
                    continue
                kind = _kind(path)[0]
                if kind == "journal":
                    continue
                if not target.is_file():
                    conflicts.append(path)
                    continue
                local_digest = _digest_file(target, _limit(path))
                if local_digest == members[path]["sha256"]:
                    continue
                if (kind == "machine-era" and parent_members is not None
                        and path in parent_members
                        and local_digest == parent_members[path]["sha256"]):
                    continue
                conflicts.append(path)
            if parent_members is not None:
                for path, prior in parent_members.items():
                    if path in members or not _mutable_path(path):
                        continue
                    target = _safe_source(root, path)
                    if not target.exists():
                        continue
                    if (not target.is_file()
                            or _digest_file(target, _limit(path)) != prior["sha256"]):
                        if _kind(path)[0] != "journal":
                            conflicts.append(path)
            if conflicts:
                raise ArchiveConflict(conflicts)
            imported = 0
            # Assets and eras are published before JSON history commit markers.
            order = {"artifact-svg": 0, "artifact-png": 0, "machine-era": 1,
                     "journal": 2, "history": 3}
            for path in sorted(members, key=lambda item: (order[_kind(item)[0]], item)):
                kind, _ = _kind(path)
                target = _safe_source(root, path)
                source = files[path]
                if kind == "journal":
                    with _journal_lock(root, _kind(path)[1]):
                        local_digest = _digest_file(target, _limit(path)) if target.exists() else None
                        if local_digest is not None and local_digest != members[path]["sha256"]:
                            if journal_policy == "keep":
                                journal_conflicts.append(path)
                                continue
                            backup = root / "archive-conflicts" / payload["archiveId"] / "local" / local_digest / path
                            cursor = root
                            for segment in backup.relative_to(root).parts:
                                cursor = cursor / segment
                                if cursor.is_symlink():
                                    raise ValueError("Symlink in archive conflict backup path")
                            backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                            os.chmod(target, 0o600)
                            if not backup.exists() and not _publish_new(target, backup):
                                raise ValueError("Could not preserve local journal before replacement")
                            os.replace(source, target)
                            _fsync_dir(target.parent)
                            imported += 1
                        elif _publish_new(source, target):
                            imported += 1
                elif (kind == "machine-era" and target.exists()
                      and _digest_file(target, _limit(path)) != members[path]["sha256"]):
                    os.replace(source, target)
                    os.chmod(target, 0o600)
                    _fsync_dir(target.parent)
                    imported += 1
                elif _publish_new(source, target):
                    imported += 1
                elif _digest_file(target, _limit(path)) != members[path]["sha256"]:
                    raise ArchiveConflict([path])
            if parent_members is not None:
                for path, prior in parent_members.items():
                    if path in members or not _mutable_path(path):
                        continue
                    target = _safe_source(root, path)
                    if (target.is_file()
                            and _digest_file(target, _limit(path)) == prior["sha256"]):
                        os.unlink(target)
                        _fsync_dir(target.parent)
        return {"archiveId": payload["archiveId"], "mode": payload["mode"], "imported": imported,
                "journalConflicts": journal_conflicts if journal_policy == "keep" else [], **counts}


# Local backup hygiene only — never part of a portable archive. Paths and
# installation identity stay out so another computer cannot reconstruct them.
CHECKPOINT_NAME = "last-export.json"
FULL_CHECKPOINT_AGE_DAYS = 30
FULL_CHECKPOINT_INCREMENTALS = 7
_UTC_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")


def _export_event(exported_at: str, local_date: str, mode: str, archive_id: str, days: int) -> dict:
    return {
        "exportedAt": exported_at,
        "localDate": local_date,
        "mode": mode,
        "archiveId": archive_id,
        "days": days,
    }


def _validate_export_event(event: object, *, require_full: bool = False) -> dict:
    if not isinstance(event, dict) or set(event) != {
        "exportedAt", "localDate", "mode", "archiveId", "days",
    }:
        raise ValueError("Invalid Ominity export checkpoint event")
    mode = event["mode"]
    if mode not in {"full", "incremental"} or (require_full and mode != "full"):
        raise ValueError("Invalid Ominity export checkpoint mode")
    if (not isinstance(event["exportedAt"], str) or not _UTC_STAMP.fullmatch(event["exportedAt"])
            or not _valid_date(event["localDate"]) or not _valid_era_id(event["archiveId"])
            or type(event["days"]) is not int or event["days"] < 1):
        raise ValueError("Invalid Ominity export checkpoint event")
    try:
        datetime.fromisoformat(event["exportedAt"].replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid Ominity export checkpoint time") from error
    return event


def _validate_checkpoint(payload: dict) -> dict:
    if set(payload) != {"last", "lastFull", "incrementalsSinceFull"}:
        raise ValueError("Invalid Ominity export checkpoint")
    last = _validate_export_event(payload["last"])
    last_full = payload["lastFull"]
    if last_full is not None:
        last_full = _validate_export_event(last_full, require_full=True)
    count = payload["incrementalsSinceFull"]
    if type(count) is not int or count < 0:
        raise ValueError("Invalid Ominity export checkpoint counter")
    if last["mode"] == "full":
        if count != 0 or last_full != last:
            raise ValueError("Full export checkpoint is inconsistent")
    elif last_full is None and count < 1:
        raise ValueError("Incremental export checkpoint is inconsistent")
    elif last_full is not None and count < 1:
        raise ValueError("Incremental export checkpoint is inconsistent")
    return {"last": last, "lastFull": last_full, "incrementalsSinceFull": count}


def _checkpoint_path(state_root: Path) -> Path:
    path = Path(state_root) / CHECKPOINT_NAME
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Invalid Ominity export checkpoint path")
    return path


def load_export_checkpoint(state_root: Path) -> dict | None:
    """Return the local last-verified-export record, or None when absent."""
    path = _checkpoint_path(state_root)
    if not path.exists():
        return None
    if path.stat().st_mode & 0o777 != 0o600:
        raise ValueError("Ominity export checkpoint must have mode 0600")
    document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    return _validate_checkpoint(verify_envelope(document, "last-export"))


def _prior_checkpoint_for_record(state_root: Path) -> dict | None:
    """Load prior hygiene, treating recoverable damage as absent so a full
    export can reset the local checkpoint after a verified ZIP exists."""
    path = _checkpoint_path(state_root)
    if not path.exists():
        return None
    try:
        return load_export_checkpoint(state_root)
    except (OSError, ValueError):
        return None


def record_export_checkpoint(state_root: Path, *, mode: str, archive_id: str, days: int,
                             now: datetime | None = None) -> dict:
    """Persist a verified export as local backup hygiene (no paths, no identity)."""
    if mode not in {"full", "incremental"}:
        raise ValueError("Export checkpoint mode must be full or incremental")
    if not _valid_era_id(archive_id) or type(days) is not int or days < 1:
        raise ValueError("Invalid export checkpoint arguments")
    stamp = now or datetime.now().astimezone()
    if stamp.tzinfo is None:
        raise ValueError("Export checkpoint time must be timezone-aware")
    # Keep the instant in UTC, but the ritual day follows the machine's local date
    # — the same clock Daily Oms and stats already use.
    exported_at = stamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    local_date = stamp.astimezone().date().isoformat()
    event = _export_event(exported_at, local_date, mode, archive_id, days)
    prior = _prior_checkpoint_for_record(state_root)
    if mode == "full":
        payload = {"last": event, "lastFull": event, "incrementalsSinceFull": 0}
    else:
        last_full = prior["lastFull"] if prior else None
        count = (prior["incrementalsSinceFull"] + 1) if prior else 1
        payload = {"last": event, "lastFull": last_full, "incrementalsSinceFull": count}
    payload = _validate_checkpoint(payload)
    root = Path(state_root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("Invalid Ominity state directory")
    os.chmod(root, 0o700)
    path = _checkpoint_path(root)
    contents = canonical_json(envelope("last-export", payload)) + b"\n"
    fd, temporary = tempfile.mkstemp(prefix=".last-export-", dir=root)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return payload


def export_checkpoint_status(state_root: Path, today: str, ritual_days: int) -> dict:
    """Describe the last verified export and whether a new full checkpoint is due."""
    if not _valid_date(today) or type(ritual_days) is not int or ritual_days < 0:
        raise ValueError("Invalid export checkpoint status arguments")
    try:
        checkpoint = load_export_checkpoint(state_root)
    except (OSError, ValueError):
        checkpoint = None
    last = checkpoint["last"] if checkpoint else None
    last_full = checkpoint["lastFull"] if checkpoint else None
    incrementals = checkpoint["incrementalsSinceFull"] if checkpoint else 0
    recommend = False
    reason = None
    if ritual_days > 0:
        if last is None:
            recommend = True
            reason = "No verified export is recorded yet. Create a full archive checkpoint."
        elif last_full is None:
            recommend = True
            reason = "Only incremental exports are recorded. Create a full archive checkpoint."
        else:
            age = (date.fromisoformat(today) - date.fromisoformat(last_full["localDate"])).days
            if age >= FULL_CHECKPOINT_AGE_DAYS:
                recommend = True
                reason = (f"Last full archive was {age} days ago. "
                          "Create a new full checkpoint.")
            elif incrementals >= FULL_CHECKPOINT_INCREMENTALS:
                recommend = True
                reason = (f"{incrementals} incremental archives since the last full export. "
                          "Create a new full checkpoint.")
    return {
        "last": last,
        "lastFull": last_full,
        "incrementalsSinceFull": incrementals,
        "recommendFull": recommend,
        "recommendation": reason,
        "fullAgeDays": FULL_CHECKPOINT_AGE_DAYS,
        "incrementalLimit": FULL_CHECKPOINT_INCREMENTALS,
    }

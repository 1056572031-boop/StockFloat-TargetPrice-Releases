#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Immutable release-anchor identity, candidate children, and session locking.

This module deliberately stops at the foundation layer.  It does not drive the
release state machine or any release activity.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import quality_evidence

ANCHOR_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1
EVIDENCE_SCHEMA_VERSION = 1
CANDIDATE_SCHEMA_VERSION = 1

_ANCHOR_ID = re.compile(r"^REL-[0-9a-f]{12}$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{32}$")
_OWNER_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_ANCHOR_FIELDS = {"schema_version", "anchor_id", "version", "baseline", "source_identity", "created_at", "metadata"}
_ANCHOR_DIGEST_FIELDS = ("schema_version", "anchor_id", "version", "baseline", "source_identity")
_SOURCE_FIELDS = {"version", "algorithm", "fingerprint", "head", "files"}
_SOURCE_FILE_FIELDS = {"path", "token"}
_CANDIDATE_FIELDS = {
    "schema_version", "parent_anchor_id", "parent_anchor_digest", "candidate_generation",
    "version", "source_identity", "artifacts",
}
_ARTIFACT_FIELDS = {"path", "token"}
_OWNER_FIELDS = {"anchor_id", "pid", "started_at", "root", "owner_token"}
_ARTIFACT_TOKEN_FILE_FIELDS = {"sha256", "entries", "kind", "content_sha256"}
_ARTIFACT_TOKEN_DIRECTORY_FIELDS = {"sha256", "entries", "kind"}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_version(version: str) -> None:
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError("version must use X.Y.Z format")


def _validate_schema_version(value: Any, expected: int, label: str) -> None:
    if type(value) is not int or value != expected:
        raise ValueError(f"unsupported {label} schema")


def _validate_artifact_token(token: Any) -> None:
    if not isinstance(token, dict):
        raise ValueError("artifact token must be an object")
    kind = token.get("kind")
    expected = _ARTIFACT_TOKEN_FILE_FIELDS if kind == "file" else _ARTIFACT_TOKEN_DIRECTORY_FIELDS if kind == "directory" else None
    if expected is None or set(token) != expected:
        raise ValueError("artifact token has invalid fields")
    if not isinstance(token.get("sha256"), str) or not _DIGEST.fullmatch(token["sha256"]):
        raise ValueError("artifact token sha256 is invalid")
    if type(token.get("entries")) is not int or token["entries"] < 1:
        raise ValueError("artifact token entries is invalid")
    if kind == "file" and (
        not isinstance(token.get("content_sha256"), str)
        or not _DIGEST.fullmatch(token["content_sha256"])
    ):
        raise ValueError("artifact token content_sha256 is invalid")


def _validate_root(root: Path) -> Path:
    root = Path(root)
    if root.is_symlink():
        raise ValueError("release root must not be a symlink")
    if not root.is_dir():
        raise ValueError(f"release root is not a directory: {root}")
    return root


def _validate_keys(value: dict[str, Any], expected: set[str], label: str) -> None:
    unknown = set(value) - expected
    missing = expected - set(value)
    if unknown:
        raise ValueError(f"{label} contains unknown fields: {sorted(unknown)}")
    if missing:
        raise ValueError(f"{label} is missing required fields: {sorted(missing)}")


def _validate_source_identity(source: Any) -> None:
    if not isinstance(source, dict):
        raise ValueError("source identity must be an object")
    _validate_keys(source, _SOURCE_FIELDS, "source identity")
    _validate_version(source["version"])
    if not isinstance(source["algorithm"], str) or not source["algorithm"]:
        raise ValueError("source identity algorithm must be a non-empty string")
    if not isinstance(source["fingerprint"], str) or not _FINGERPRINT.fullmatch(source["fingerprint"]):
        raise ValueError("source identity fingerprint is invalid")
    if not isinstance(source["head"], str) or not source["head"]:
        raise ValueError("source identity head must be a non-empty string")
    if not isinstance(source["files"], list) or not source["files"]:
        raise ValueError("source identity files must be a non-empty array")
    for entry in source["files"]:
        if not isinstance(entry, dict):
            raise ValueError("source identity file entry must be an object")
        _validate_keys(entry, _SOURCE_FILE_FIELDS, "source identity file entry")
        if not isinstance(entry["path"], str) or not entry["path"] or Path(entry["path"]).is_absolute():
            raise ValueError("source identity file path is invalid")
        if not isinstance(entry["token"], str) or not entry["token"]:
            raise ValueError("source identity file token is invalid")
        if not re.fullmatch(r"(?:[0-7]{4}:[0-9a-f]{64}|link:.+)", entry["token"]):
            raise ValueError("source identity file token has invalid shape")


def _validate_anchor(anchor: Any) -> None:
    if not isinstance(anchor, dict):
        raise ValueError("anchor must be an object")
    _validate_keys(anchor, _ANCHOR_FIELDS, "release anchor")
    _validate_schema_version(anchor["schema_version"], ANCHOR_SCHEMA_VERSION, "release anchor")
    if not isinstance(anchor["anchor_id"], str) or not _ANCHOR_ID.fullmatch(anchor["anchor_id"]):
        raise ValueError("invalid release anchor id")
    _validate_version(anchor["version"])
    baseline = anchor["baseline"]
    if baseline is not None and (not isinstance(baseline, str) or not _COMMIT.fullmatch(baseline)):
        raise ValueError("baseline must be a 40-character lowercase commit id or null")
    _validate_source_identity(anchor["source_identity"])
    if anchor["source_identity"]["version"] != anchor["version"]:
        raise ValueError("anchor and source identity versions differ")
    if not isinstance(anchor["created_at"], str) or not anchor["created_at"]:
        raise ValueError("anchor created_at must be a non-empty string")
    if not isinstance(anchor["metadata"], dict):
        raise ValueError("anchor metadata must be an object")


def _validate_artifact_path_text(value: Any) -> str:
    if not isinstance(value, str) or not value or value.startswith("/"):
        raise ValueError("candidate artifact path is invalid")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("candidate artifact path must not contain empty, '..', or '.' segments")
    return value


def _relative_artifact(root: Path, path: Path) -> tuple[Path, str]:
    root = _validate_root(root)
    root_real = root.resolve()
    path = Path(path)
    _validate_artifact_path_text(path.as_posix())
    candidate = root / path
    if not candidate.exists() or candidate.is_symlink():
        raise ValueError("artifact must exist and must not be a symlink")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("artifact path contains a symlinked intermediate directory")
    candidate_real = candidate.resolve()
    try:
        candidate_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError("artifact realpath escapes release root") from exc
    return candidate, path.as_posix()


def source_identity(root: Path, version: str) -> dict[str, Any]:
    """Return the source identity used by the existing gate-stamp algorithm."""
    _validate_root(root)
    _validate_version(version)
    snapshot = quality_evidence.source_snapshot(root)
    result = {
        "version": version,
        "algorithm": snapshot["algorithm"],
        "fingerprint": snapshot["fingerprint"],
        "head": snapshot["head"],
        "files": snapshot["files"],
    }
    _validate_source_identity(result)
    return result


def candidate_identity(
    root: Path,
    source: dict[str, Any],
    version: str,
    artifacts: dict[str, Path],
    *,
    parent_anchor: dict[str, Any],
    candidate_generation: int,
) -> dict[str, Any]:
    """Build an immutable candidate child bound to a current anchor and source."""
    _validate_root(root)
    _validate_version(version)
    _validate_source_identity(source)
    if source["version"] != version:
        raise ValueError("candidate and source identity versions differ")
    if not isinstance(parent_anchor, dict):
        raise ValueError("parent anchor must be an object")
    _validate_anchor(parent_anchor)
    parent_anchor_id = parent_anchor["anchor_id"]
    parent_anchor_digest = anchor_digest(parent_anchor)
    if parent_anchor["version"] != version or parent_anchor["source_identity"] != source:
        raise ValueError("candidate parent anchor does not match candidate source")
    if type(candidate_generation) is not int or candidate_generation < 1:
        raise ValueError("candidate generation must be a positive integer")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("candidate artifacts must be a non-empty object")
    current_source = source_identity(root, version)
    if source != current_source:
        raise ValueError("candidate source identity does not match current release root")
    bound: dict[str, Any] = {}
    for role, raw_path in sorted(artifacts.items()):
        if not isinstance(role, str) or not role:
            raise ValueError("artifact role must be a non-empty string")
        path, relative = _relative_artifact(root, raw_path)
        bound[role] = {"path": relative, "token": quality_evidence.artifact_token(path)}
    child = {
        "schema_version": CANDIDATE_SCHEMA_VERSION,
        "parent_anchor_id": parent_anchor_id,
        "parent_anchor_digest": parent_anchor_digest,
        "candidate_generation": candidate_generation,
        "version": version,
        "source_identity": source,
        "artifacts": bound,
    }
    _validate_candidate(child)
    return child


def _validate_candidate(candidate: Any) -> None:
    if not isinstance(candidate, dict):
        raise ValueError("candidate must be an object")
    _validate_keys(candidate, _CANDIDATE_FIELDS, "candidate")
    _validate_schema_version(candidate["schema_version"], CANDIDATE_SCHEMA_VERSION, "candidate")
    if not isinstance(candidate["parent_anchor_id"], str) or not _ANCHOR_ID.fullmatch(candidate["parent_anchor_id"]):
        raise ValueError("invalid parent anchor id")
    if not isinstance(candidate["parent_anchor_digest"], str) or not _DIGEST.fullmatch(candidate["parent_anchor_digest"]):
        raise ValueError("invalid parent anchor digest")
    if type(candidate["candidate_generation"]) is not int or candidate["candidate_generation"] < 1:
        raise ValueError("candidate generation must be a positive integer")
    _validate_version(candidate["version"])
    _validate_source_identity(candidate["source_identity"])
    if candidate["source_identity"]["version"] != candidate["version"]:
        raise ValueError("candidate and source identity versions differ")
    if not isinstance(candidate["artifacts"], dict) or not candidate["artifacts"]:
        raise ValueError("candidate artifacts must be a non-empty object")
    for role, artifact in candidate["artifacts"].items():
        if not isinstance(role, str) or not role:
            raise ValueError("candidate artifact role is invalid")
        if not isinstance(artifact, dict):
            raise ValueError("candidate artifact must be an object")
        _validate_keys(artifact, _ARTIFACT_FIELDS, "candidate artifact")
        if not isinstance(artifact["path"], str):
            raise ValueError("candidate artifact path is invalid")
        _validate_artifact_path_text(artifact["path"])
        if not isinstance(artifact["token"], dict):
            raise ValueError("candidate artifact token must be an object")
        _validate_artifact_token(artifact["token"])


def validate_candidate(root: Path, candidate: dict[str, Any], anchor_path: Path | None = None) -> dict[str, Any]:
    """Validate a candidate against its persisted anchor and the current release root."""
    return _validate_candidate_for_root(root, candidate, anchor_path, require_current_source=True)


def validate_frozen_candidate(root: Path, candidate: dict[str, Any], anchor_path: Path | None = None) -> dict[str, Any]:
    """Validate immutable candidate bytes after the release tree has advanced.

    This is deliberately narrower than :func:`validate_candidate`: it still
    authenticates the persisted anchor, child digest and artifact tokens, but
    does not treat a later archival commit as a reason to rewrite a frozen
    release identity.
    """
    return _validate_candidate_for_root(root, candidate, anchor_path, require_current_source=False)


def _validate_candidate_for_root(root: Path, candidate: dict[str, Any], anchor_path: Path | None,
                                 *, require_current_source: bool) -> dict[str, Any]:
    """Shared candidate validation with an explicit current-source boundary."""
    root = _validate_root(root)
    if isinstance(candidate, dict) and isinstance(candidate.get("candidate_identity"), dict):
        identity = candidate["candidate_identity"]
        child_path = identity.get("candidate_path")
        if not isinstance(child_path, str):
            raise ValueError("candidate child path is missing")
        child = read_json(Path(child_path), root=root, label="candidate child")
        if identity.get("candidate_digest") != candidate_digest(child):
            raise ValueError("candidate child digest mismatch")
        anchor_path_value = candidate.get("anchor_path")
        if not isinstance(anchor_path_value, str):
            raise ValueError("candidate state anchor path is missing")
        return _validate_candidate_bound(root, child, Path(anchor_path_value), require_roles=True,
                                         require_current_source=require_current_source)
    if anchor_path is None:
        raise ValueError("candidate anchor path is required")
    return _validate_candidate_bound(root, candidate, Path(anchor_path), require_roles=False,
                                     require_current_source=require_current_source)


def _validate_candidate_bound(root: Path, candidate: dict[str, Any], anchor_path: Path,
                              *, require_roles: bool, require_current_source: bool = True) -> dict[str, Any]:
    _validate_candidate(candidate)
    if require_roles and set(candidate["artifacts"]) != {"app", "dmg", "zip", "ota_manifest"}:
        raise ValueError("candidate roles must be exactly app/dmg/zip/ota_manifest")
    anchor = load_anchor(Path(anchor_path), root=root)
    if candidate["version"] != anchor["version"] or candidate["source_identity"] != anchor["source_identity"]:
        raise ValueError("candidate version/source identity does not match persisted anchor")
    if candidate["parent_anchor_id"] != anchor["anchor_id"]:
        raise ValueError("candidate parent anchor id does not match persisted anchor")
    if candidate["parent_anchor_digest"] != anchor_digest(anchor):
        raise ValueError("candidate parent anchor digest does not match persisted anchor")
    if require_current_source:
        current_source = source_identity(root, candidate["version"])
        if candidate["source_identity"] != current_source:
            raise ValueError("candidate source identity drifted from release root")
    resolved: dict[str, Path] = {}
    for role, artifact in candidate["artifacts"].items():
        path, relative = _relative_artifact(root, Path(artifact["path"]))
        if relative != artifact["path"] or quality_evidence.artifact_token(path) != artifact["token"]:
            raise ValueError(f"candidate artifact drifted: {role}")
        if require_roles:
            expected_kind = "directory" if role == "app" else "file"
            if artifact["token"].get("kind") != expected_kind:
                raise ValueError(f"candidate artifact kind invalid: {role}")
        resolved[role] = path
    if require_roles:
        manifest = quality_evidence.load(resolved["ota_manifest"])
        archive = manifest.get("archive")
        if (manifest.get("version") != candidate["version"] or not isinstance(archive, dict)
                or archive.get("sha256") != quality_evidence.sha256_file(resolved["zip"])
                or type(archive.get("size")) is not int
                or archive["size"] != resolved["zip"].stat().st_size):
            raise ValueError("OTA manifest does not match current ZIP bytes")
    return candidate


def load_candidate(path: Path, root: Path, anchor_path: Path) -> dict[str, Any]:
    try:
        value = read_json(Path(path), root=root, label="release candidate")
    except ValueError as exc:
        raise ValueError(f"invalid release candidate: {path}") from exc
    return validate_candidate(root, value, anchor_path)

def _required_open_flags(*, write: bool = False) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if not isinstance(nofollow, int) or nofollow == 0:
        raise RuntimeError("safe release file access requires O_NOFOLLOW")
    if not isinstance(getattr(os, "supports_dir_fd", None), set) or os.open not in os.supports_dir_fd:
        raise RuntimeError("safe release file access requires dir_fd support")
    flags = nofollow | (os.O_RDWR if write else os.O_RDONLY)
    return flags


def _open_directory_fd(path: Path, *, create: bool = False) -> int:
    """Open a directory through lexical descriptor-relative, no-follow opens."""
    raw_path = Path(path)
    if not raw_path.is_absolute() or any(part in {"", ".", ".."} for part in raw_path.parts):
        raise OSError(f"unsafe directory path: {raw_path}")
    canonical = Path(os.path.realpath(raw_path))
    if raw_path != canonical:
        allowed_system_alias = (
            len(raw_path.parts) >= 2
            and raw_path.parts[1] in {"var", "tmp"}
            and canonical.parts[:3] == ("/", "private", raw_path.parts[1])
            and raw_path.parts[0:2] == ("/", raw_path.parts[1])
        )
        if not allowed_system_alias:
            raise OSError(f"unsafe directory path: {raw_path}")
        for index in range(2, len(raw_path.parts)):
            prefix = Path(*raw_path.parts[: index + 1])
            if prefix.is_symlink():
                raise OSError(f"unsafe directory path: {raw_path}")
    path = canonical
    parts = path.parts
    flags = _required_open_flags()
    directory_fd = os.open(os.sep, flags)
    try:
        for component in parts[1:]:
            try:
                child_fd = os.open(component, flags, dir_fd=directory_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=directory_fd)
                except FileExistsError:
                    pass
                child_fd = os.open(component, flags, dir_fd=directory_fd)
            if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
                os.close(child_fd)
                raise NotADirectoryError(component)
            os.close(directory_fd)
            directory_fd = child_fd
        return directory_fd
    except BaseException:
        os.close(directory_fd)
        raise


def _path_relative_to_root(path: Path, root: Path) -> tuple[int, str]:
    root = _validate_root(root).resolve()
    path = Path(path)
    if not path.is_absolute():
        path = root / path
    path = path.resolve(strict=False)
    try:
        path = path.relative_to(root)
    except ValueError as exc:
        raise ValueError("release file is outside its bound root") from exc
    if any(part in {"", ".", ".."} for part in path.parts) or not path.parts:
        raise ValueError("release file path is invalid")
    return _open_directory_fd(root), path.as_posix()


def _read_bytes(path: Path, *, root: Path | None = None) -> bytes:
    path = Path(path)
    if root is None:
        directory_fd = _open_directory_fd(path.parent)
        name = path.name
    else:
        directory_fd, relative = _path_relative_to_root(path, root)
        parts = relative.split("/")
        for component in parts[:-1]:
            child_fd = os.open(component, _required_open_flags(), dir_fd=directory_fd)
            if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
                os.close(child_fd)
                os.close(directory_fd)
                raise NotADirectoryError(component)
            os.close(directory_fd)
            directory_fd = child_fd
        name = parts[-1]
    try:
        fd = os.open(name, _required_open_flags(), dir_fd=directory_fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"release file is not regular: {path}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)


def read_json(path: Path, *, root: Path | None = None, label: str = "release JSON") -> dict[str, Any]:
    try:
        value = json.loads(_read_bytes(Path(path), root=root).decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"invalid {label}: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"invalid {label}: {path}")
    return value


def open_lock_descriptor(path: Path, *, create_parent: bool = True):
    """Open a regular lock file relative to a no-follow parent directory."""
    path = Path(path)
    directory_fd = _open_directory_fd(path.parent, create=True)
    try:
        flags = _required_open_flags(write=True) | os.O_CREAT
        try:
            fd = os.open(path.name, flags, 0o600, dir_fd=directory_fd)
        except FileNotFoundError:
            # The parent descriptor is authoritative; retry once after a fresh no-follow open.
            os.close(directory_fd)
            directory_fd = _open_directory_fd(path.parent, create=True)
            fd = os.open(path.name, flags, 0o600, dir_fd=directory_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise RuntimeError("safe lock file must be regular")
        return os.fdopen(fd, "a+", encoding="utf-8")
    except BaseException:
        raise
    finally:
        os.close(directory_fd)


def _create_no_replace(path: Path, value: dict[str, Any]) -> None:
    payload = _canonical(value) + b"\n"
    directory_fd = _open_directory_fd(Path(path).parent, create=True)
    name = Path(path).name
    if not name or name in {".", ".."}:
        os.close(directory_fd)
        raise OSError(f"unsafe file path: {path}")
    try:
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | _required_open_flags(write=True),

            0o644,
            dir_fd=directory_fd,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try:
                os.unlink(name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            raise
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def create_anchor(root: Path, path: Path, version: str, baseline: str | None) -> dict[str, Any]:
    """Create and persist an anchor whose identity never contains candidate state."""
    _validate_root(root)
    _validate_version(version)
    if baseline is not None and not _COMMIT.fullmatch(baseline):
        raise ValueError("baseline must be a 40-character lowercase commit id or null")
    anchor = {
        "schema_version": ANCHOR_SCHEMA_VERSION,
        "anchor_id": "REL-" + uuid.uuid4().hex[:12],
        "version": version,
        "baseline": baseline,
        "source_identity": source_identity(root, version),
        "created_at": _now(),
        "metadata": {},
    }
    _validate_anchor(anchor)
    _create_no_replace(Path(path), anchor)
    return anchor


def create_candidate(
    root: Path,
    path: Path,
    anchor: dict[str, Any],
    candidate_generation: int,
    artifacts: dict[str, Path],
    *,
    anchor_path: Path | None = None,
) -> dict[str, Any]:
    """Persist a candidate child once; never overwrite an existing child."""
    _validate_anchor(anchor)
    if anchor_path is not None and load_anchor(Path(anchor_path), root=root) != anchor:
        raise ValueError("parent anchor does not match persisted anchor")
    path = Path(path)
    if path.is_symlink():
        raise FileExistsError(f"candidate already exists: {path}")
    candidate = candidate_identity(
        root,
        anchor["source_identity"],
        anchor["version"],
        artifacts,
        parent_anchor=anchor,
        candidate_generation=candidate_generation,
    )
    _create_no_replace(path, candidate)
    return candidate


def load_anchor(path: Path, *, root: Path | None = None) -> dict[str, Any]:
    """Load and strictly validate an anchor through a bound no-follow read."""
    try:
        value = read_json(Path(path), root=root, label="release anchor")
    except ValueError as exc:
        raise ValueError(f"invalid release anchor: {path}") from exc
    _validate_anchor(value)
    return value


def anchor_digest(anchor: dict[str, Any]) -> str:
    """Digest only immutable anchor identity; candidate children are separate."""
    _validate_anchor(anchor)
    payload = {key: anchor[key] for key in _ANCHOR_DIGEST_FIELDS}
    return hashlib.sha256(_canonical(payload)).hexdigest()


def candidate_digest(candidate: dict[str, Any]) -> str:
    """Digest the complete immutable candidate child identity."""
    _validate_candidate(candidate)
    return hashlib.sha256(_canonical(candidate)).hexdigest()


def write_atomic(path: Path, value: dict[str, Any]) -> None:
    """Write JSON through a descriptor-relative temp file and fsync both file and directory."""
    write_atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def write_atomic_text(path: Path, text: str) -> None:
    """Atomically replace a UTF-8 evidence file through safe descriptor-relative I/O."""
    if not isinstance(text, str):
        raise ValueError("atomic evidence text must be a string")
    _write_atomic_bytes(Path(path), text.encode("utf-8"))


def _write_atomic_bytes(path: Path, payload: bytes) -> None:
    """Replace one regular file only after all bytes and metadata reach storage."""
    path = Path(path)
    directory_fd = _open_directory_fd(path.parent, create=True)
    name = path.name
    if not name or name in {".", ".."}:
        os.close(directory_fd)
        raise OSError(f"unsafe file path: {path}")
    temporary = f".{name}.{uuid.uuid4().hex}"
    try:
        fd = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | _required_open_flags(write=True),

            0o600,
            dir_fd=directory_fd,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory_fd)





def _lock_path(root: Path, anchor_id: str) -> Path:
    _validate_root(root)
    if not isinstance(anchor_id, str) or not _ANCHOR_ID.fullmatch(anchor_id):
        raise ValueError("invalid release anchor id")
    return root / ".release-session-locks" / f"{anchor_id}.lock"


def _lock_directory(root: Path) -> tuple[Path, int]:
    lock_dir = root / ".release-session-locks"
    try:
        directory_fd = _open_directory_fd(lock_dir, create=True)
    except OSError as exc:
        raise RuntimeError("session_busy: lock directory is not a real directory") from exc
    return lock_dir, directory_fd


def _open_lock_file(directory_fd: int, name: str):
    try:
        fd = os.open(
            name,
            _required_open_flags(write=True) | os.O_CREAT,
            0o600,
            dir_fd=directory_fd,
        )
    except OSError as exc:
        raise RuntimeError("session_busy: lock file cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("session_busy: lock file is not a regular file")
        return os.fdopen(fd, "a+", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _pid_identity(pid: int) -> str | None:
    """Return the OS process start identity, or None when it cannot be proved."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    identity = result.stdout.strip()
    return identity if result.returncode == 0 and identity else None


def _pid_is_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _validate_owner(owner: Any, root: Path, anchor_id: str) -> None:
    try:
        if not isinstance(owner, dict):
            raise ValueError("lock owner record is invalid")
        if set(owner) - _OWNER_FIELDS or not _OWNER_FIELDS.issuperset(owner):
            raise ValueError("lock owner record is invalid")
        if owner.get("anchor_id") != anchor_id or not isinstance(owner.get("anchor_id"), str) or not _ANCHOR_ID.fullmatch(owner["anchor_id"]):
            raise ValueError("lock owner anchor is invalid")
        if type(owner.get("pid")) is not int or owner["pid"] <= 0:
            raise ValueError("lock owner pid is invalid")
        if not isinstance(owner.get("started_at"), str) or not owner["started_at"]:
            raise ValueError("lock owner start time is invalid")
        if not isinstance(owner.get("root"), str) or Path(owner["root"]).resolve() != root.resolve():
            raise ValueError("lock owner root is invalid")
        if not isinstance(owner.get("owner_token"), str) or not _OWNER_TOKEN.fullmatch(owner["owner_token"]):
            raise ValueError("lock owner token is invalid")
    except (TypeError, ValueError) as exc:
        raise RuntimeError("session_busy: " + str(exc)) from exc


@contextlib.contextmanager
def acquire_session_lock(root: Path, anchor_id: str) -> Iterator[None]:
    """Acquire an exclusive lock, reclaiming only a strictly valid dead owner."""
    root = _validate_root(root)
    path = _lock_path(root, anchor_id)
    lock_dir, lock_directory_fd = _lock_directory(root)
    try:
        stream = _open_lock_file(lock_directory_fd, path.name)
    finally:
        os.close(lock_directory_fd)
    owner_token = uuid.uuid4().hex
    owner_identity = _pid_identity(os.getpid())
    if owner_identity is None:
        stream.close()
        raise RuntimeError("session_busy: current process identity cannot be proved")
    owner = {
        "anchor_id": anchor_id,
        "pid": os.getpid(),
        "started_at": owner_identity,
        "root": str(root.resolve()),
        "owner_token": owner_token,
    }
    acquired = False
    try:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as exc:
            raise RuntimeError("session_busy: anchor lock is held by a live owner") from exc

        try:
            stream.seek(0)
            raw = stream.read()
            existing: dict[str, Any] | None = None
            if raw.strip():
                try:
                    loaded = json.loads(raw)
                except (json.JSONDecodeError, UnicodeError) as exc:
                    raise RuntimeError("session_busy: lock owner record is corrupt") from exc
                _validate_owner(loaded, root, anchor_id)
                existing = loaded
                if existing["pid"] == os.getpid():
                    raise RuntimeError("session_busy: anchor already owned by this process")
            if existing is not None and _pid_is_alive(existing["pid"]):
                identity = _pid_identity(existing["pid"])
                if identity is None or identity != existing["started_at"]:
                    raise RuntimeError("session_busy: owner identity cannot be proved or does not match")
                raise RuntimeError("session_busy: anchor lock owner is still running")

            stream.seek(0)
            stream.truncate()
            json.dump(owner, stream, ensure_ascii=True, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            yield
        finally:
            if acquired:
                try:
                    stream.seek(0)
                    try:
                        current = json.loads(stream.read())
                    except (json.JSONDecodeError, OSError, UnicodeError):
                        current = None
                    if isinstance(current, dict) and current.get("owner_token") == owner_token:
                        stream.seek(0)
                        stream.truncate()
                        stream.flush()
                        os.fsync(stream.fileno())
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()

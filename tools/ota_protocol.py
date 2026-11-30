"""Local-only OTA publication protocol and recovery receipts.

This module models the irreversible OTA sequence without performing transport I/O.
Callers inject readers and actions so the protocol can be exercised entirely offline.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from enum import Enum
from pathlib import Path
from typing import Any, Callable, cast

from tools import release_anchor


class RemoteAssetStatus(str, Enum):
    SAME = "same"
    DIFFERENT = "different"
    UNKNOWN = "unknown"


OTA_SUBSTEPS = (
    "zip_upload_or_reuse",
    "zip_readback",
    "release_body_update_readback",
    "manifest_pointer_update",
    "manifest_pointer_readback",
    "legacy_manifest_update_readback",
    "live_manifest_final_readback",
    "sequence_mark_published",
)

_SCHEMA_VERSION = 1


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def remote_asset_status(candidate: bytes, reader: Callable[[], bytes | None]) -> RemoteAssetStatus:
    """Classify a remote readback without treating inability to read as a mismatch."""
    try:
        remote = reader()
    except Exception:
        return RemoteAssetStatus.UNKNOWN
    if not isinstance(remote, bytes):
        return RemoteAssetStatus.UNKNOWN
    return RemoteAssetStatus.SAME if remote == candidate else RemoteAssetStatus.DIFFERENT


def _identity(anchor: dict[str, Any], candidate_digest: str) -> dict[str, str]:
    anchor_id = anchor.get("id") or anchor.get("anchor_id")
    anchor_hash = anchor.get("digest") or anchor.get("anchor_digest")
    if not isinstance(anchor_id, str) or not anchor_id:
        raise ValueError("OTA anchor id 无效")
    if not isinstance(anchor_hash, str) or not anchor_hash:
        raise ValueError("OTA anchor digest 无效")
    if not isinstance(candidate_digest, str) or not candidate_digest:
        raise ValueError("OTA candidate digest 无效")
    return {"anchor_id": anchor_id, "anchor_digest": anchor_hash,
            "candidate_digest": candidate_digest}


def _validate_step(step: str) -> None:
    if step not in OTA_SUBSTEPS:
        raise ValueError("未知 OTA 子步骤: " + str(step))


def _validate_receipt(receipt: dict[str, Any], identity: dict[str, str], *, require_success: bool = True) -> None:
    for key, expected in identity.items():
        if receipt.get(key) != expected:
            raise ValueError("OTA receipt 身份不匹配: " + key)
    if receipt.get("inflight") is not False:
        raise ValueError("OTA receipt inflight 未收口")
    if require_success and receipt.get("exit_code") != 0:
        raise ValueError("OTA receipt 退出码不是 0")
    if not isinstance(receipt.get("started_at"), str) or not isinstance(receipt.get("ended_at"), str):
        raise ValueError("OTA receipt 时间无效")


class OtaReceiptStore:
    """Atomic JSON receipt store for one frozen OTA candidate."""

    def __init__(self, path: Path, anchor: dict[str, Any], candidate_digest: str):
        self.path = Path(path)
        self.identity = _identity(anchor, candidate_digest)
        self.value = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema_version": _SCHEMA_VERSION, **self.identity,
                    "receipts": {}, "receipt_history": {}, "inflight": None}
        value = release_anchor.read_json(self.path, label="OTA receipt")
        if value.get("schema_version") != _SCHEMA_VERSION:
            raise ValueError("OTA receipt schema 无效")
        for key, expected in self.identity.items():
            if value.get(key) != expected:
                raise ValueError("OTA receipt 身份不匹配: " + key)
        if not isinstance(value.get("receipts"), dict):
            raise ValueError("OTA receipt receipts 无效")
        history = value.setdefault("receipt_history", {})
        if not isinstance(history, dict):
            raise ValueError("OTA receipt history 无效")
        inflight = value.get("inflight")
        if inflight is not None and (not isinstance(inflight, dict) or inflight.get("inflight") is not True):
            raise ValueError("OTA receipt inflight 无效")
        return value

    def _save(self) -> None:
        release_anchor.write_atomic(self.path, self.value)

    def begin(self, step: str, target: str, argv: list[str], action: str) -> dict[str, Any]:
        _validate_step(step)
        if self.value.get("inflight") is not None:
            raise ValueError("OTA receipt 有 inflight 步骤，拒绝并发或覆盖")
        previous = self.value["receipts"].get(step)
        if previous is not None:
            _validate_receipt(previous, self.identity, require_success=False)
            if previous.get("exit_code") == 0:
                raise ValueError("OTA 子步骤已收口，不重复执行: " + step)
            self.value.setdefault("receipt_history", {}).setdefault(step, []).append(dict(previous))
            del self.value["receipts"][step]
        if not isinstance(target, str) or not target or not isinstance(argv, list) or not argv:
            raise ValueError("OTA receipt 目标或 argv 无效")
        started = _now()
        self.value["inflight"] = {
            **self.identity, "step": step, "target": target, "argv": argv,
            "action": action, "started_at": started, "inflight": True,
            "owner_pid": os.getpid(), "owner_started_at": started, "owner_token": hashlib.sha256(
                (started + str(os.getpid()) + step).encode("utf-8")
            ).hexdigest(),
        }
        self._save()
        return dict(self.value["inflight"])

    def finish(self, step: str, *, candidate_bytes: bytes | None = None,
               remote_digest: str | None = None, exit_code: int = 0) -> dict[str, Any]:
        _validate_step(step)
        inflight = self.value.get("inflight")
        if not isinstance(inflight, dict) or inflight.get("step") != step:
            raise ValueError("OTA 子步骤没有匹配的 inflight 记录")
        if type(exit_code) is not int:
            raise ValueError("OTA receipt exit_code 无效")
        receipt = {key: inflight[key] for key in (
            "anchor_id", "anchor_digest", "candidate_digest", "step", "target", "argv",
            "action", "started_at")}
        receipt.update({
            "ended_at": _now(), "exit_code": exit_code,
            "raw_sha256": _sha256(candidate_bytes) if isinstance(candidate_bytes, bytes) else None,
            "remote_digest": remote_digest,
            "inflight": False,
        })
        _validate_receipt(receipt, self.identity, require_success=False)
        self.value["receipts"][step] = receipt
        self.value["inflight"] = None
        self._save()
        return receipt

    def confirmed_steps(self) -> tuple[str, ...]:
        result = []
        for step in OTA_SUBSTEPS:
            receipt = self.value["receipts"].get(step)
            if receipt is None:
                continue
            _validate_receipt(receipt, self.identity, require_success=False)
            if receipt.get("exit_code") != 0:
                continue
            result.append(step)
        return tuple(result)


def _owner_alive(record: dict[str, Any]) -> bool:
    pid = record.get("owner_pid")
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def reconcile_inflight(store: "OtaReceiptStore", *, owner_alive: Callable[[dict[str, Any]], bool] = _owner_alive,
                       remote_reader: Callable[[], RemoteAssetStatus]) -> str:
    inflight = store.value.get("inflight")
    if not isinstance(inflight, dict):
        raise ValueError("OTA receipt 没有 inflight 记录")
    if owner_alive(inflight):
        raise ValueError("OTA inflight owner 仍活跃，拒绝恢复")
    status = remote_reader()
    if status is RemoteAssetStatus.UNKNOWN:
        raise ValueError("unknown: 无法确认 inflight 的远端状态，保留现场")
    if status is RemoteAssetStatus.DIFFERENT:
        raise ValueError("different: inflight 的远端状态与候选冲突，保留现场")
    store.finish(inflight["step"], exit_code=0)
    return "finished"


def reconcile_online_release(anchor: dict[str, Any], *, read_only: bool = True,
                             ledger: dict[str, Any] | None = None,
                             reader: Callable[[], bytes | None] | None = None,
                             writer: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Return an online observation only; never turn unknown into publishable state."""
    if not read_only:
        raise ValueError("reconcile_online_release 必须 read_only=True")
    if writer is not None:
        # The seam is accepted for tests and callers, but this function is pure read.
        raise ValueError("reconcile_online_release 不接受写入动作")
    candidate = anchor.get("candidate_bytes")
    if not isinstance(candidate, bytes) or reader is None:
        status = RemoteAssetStatus.UNKNOWN
    else:
        status = remote_asset_status(candidate, reader)
    online_unknown = status is RemoteAssetStatus.UNKNOWN
    return {
        "status": "online_unknown" if online_unknown else "online_same" if status is RemoteAssetStatus.SAME else "online_different",
        "remote_asset_status": status.value,
        "ledger_status": (ledger or {}).get("status"),
        "complete": False if online_unknown else status is RemoteAssetStatus.SAME,
        "cache_hit": False if online_unknown else status is RemoteAssetStatus.SAME,
        "publish_prepared": False if online_unknown else status is RemoteAssetStatus.SAME,
        "write_attempted": False,
        "read_only": True,
        "allowed_transitions": [] if online_unknown else ["observed"],
    }


def resume_ota_substep(anchor: dict[str, Any], candidate: dict[str, Any], store: OtaReceiptStore,
                       *, remote_reader: Callable[[str], bytes | None],
                       perform: Callable[[str], Any]) -> dict[str, Any]:
    """Find the first unconfirmed OTA step, checking an uploaded ZIP before continuing."""
    identity = _identity(anchor, cast(str, candidate.get("digest")))
    if store.identity != identity:
        raise ValueError("OTA resume anchor/candidate 身份不匹配")
    if store.value.get("inflight") is not None:
        raise ValueError("OTA resume 发现未收口 inflight，停止")
    confirmed = set(store.confirmed_steps())
    if "zip_upload_or_reuse" in confirmed:
        zip_bytes = candidate.get("zip")
        if not isinstance(zip_bytes, bytes):
            raise ValueError("OTA candidate 缺少 ZIP 原始字节")
        status = remote_asset_status(zip_bytes, lambda: remote_reader("zip_upload_or_reuse"))
        if status is RemoteAssetStatus.DIFFERENT:
            raise ValueError("different: 线上 ZIP 与候选字节不同，拒绝覆盖")
        if status is RemoteAssetStatus.UNKNOWN:
            raise ValueError("unknown: 无法确认线上 ZIP，停止续做")
    for step in OTA_SUBSTEPS:
        if step not in confirmed:
            perform(step)
            return {"resume_from": step, "confirmed": sorted(confirmed, key=OTA_SUBSTEPS.index),
                    "remote_status": RemoteAssetStatus.SAME.value if "zip_upload_or_reuse" in confirmed else None}
    return {"resume_from": None, "confirmed": list(OTA_SUBSTEPS), "remote_status": RemoteAssetStatus.SAME.value}
